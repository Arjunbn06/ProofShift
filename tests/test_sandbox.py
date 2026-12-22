"""UNIT / MOCKED tests for Phase 6: backend/services/sandbox.py.

NOTE: These tests validate security guards, command construction, error handling,
and mocked lifecycle behavior WITHOUT launching real Docker containers.
See `tests/test_sandbox_integration.py` for LIVE Docker integration tests.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from backend.services.sandbox import (
    CONTAINER_LABEL_KEY,
    CONTAINER_LABEL_VALUE,
    DEFAULT_RUNNER_IMAGE,
    DockerStatus,
    SandboxLimits,
    SandboxRunConfig,
    SandboxSecurityError,
    _extract_verified_junit,
    build_docker_run_command,
    generate_container_name,
    run_pytest_in_sandbox,
    validate_mount_path,
    validate_no_unsafe_symlinks,
    validate_safe_relative_path,
)


def _make_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    ws = tmp_path / "workspace"
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    reports = tmp_path / "reports"
    reports.mkdir()
    out = tmp_path / "out"
    out.mkdir()
    return ws, reports, out


def test_build_docker_run_command_enforces_all_security_flags(tmp_path: Path):
    ws, reports, out = _make_workspace(tmp_path)
    extra_test = tmp_path / "test_reproducer.py"
    extra_test.write_text("def test_repro():\n    assert 1 == 1\n", encoding="utf-8")

    cfg = SandboxRunConfig(
        workspace_dir=ws,
        output_dir=out,
        test_mount_path=extra_test,
        pythonpath_subdir="src",
        label="cand_a",
        limits=SandboxLimits(
            cpus="1.5",
            memory="256m",
            pids_limit=64,
            timeout_seconds=30.0,
            user="10001:10001",
        ),
    )
    cmd = build_docker_run_command(
        cfg,
        container_name="proofshift-sbx-test-1234",
        reports_dir=reports,
        junit_filename="cand_a.junit.xml",
    )

    assert cmd[:2] == ["docker", "run"]
    assert "--rm" in cmd
    assert "--init" in cmd
    assert "--read-only" in cmd
    assert "--privileged" not in cmd
    assert "docker.sock" not in " ".join(cmd).lower()

    def _flag_value(flag: str) -> str:
        idx = cmd.index(flag)
        return cmd[idx + 1]

    assert _flag_value("--network") == "none"
    assert _flag_value("--ipc") == "private"
    assert _flag_value("--cap-drop") == "ALL"
    assert _flag_value("--security-opt") == "no-new-privileges:true"
    assert _flag_value("--user") == "10001:10001"
    assert _flag_value("--cpus") == "1.5"
    assert _flag_value("--memory") == "256m"
    assert _flag_value("--memory-swap") == "256m"
    assert _flag_value("--pids-limit") == "64"
    assert _flag_value("--label") == f"{CONTAINER_LABEL_KEY}={CONTAINER_LABEL_VALUE}"
    assert "noexec" in _flag_value("--tmpfs")
    assert "nosuid" in _flag_value("--tmpfs")

    # Verify read-only workspace and test mounts; separate rw reports mount.
    docker_args = cmd[: cmd.index(DEFAULT_RUNNER_IMAGE)]
    mounts = [docker_args[i + 1] for i, tok in enumerate(docker_args) if tok == "-v"]
    assert any(m.endswith(":/workspace:ro") for m in mounts)
    assert any(m.endswith(":/tests/test_reproducer.py:ro") for m in mounts)
    assert any(m.endswith(":/reports:rw") for m in mounts)
    assert len(mounts) == 3

    # Verify container pytest invocation uses explicit rootdir and junitxml inside /reports.
    assert DEFAULT_RUNNER_IMAGE in cmd
    assert "/tests/test_reproducer.py" in cmd
    assert "--junitxml=/reports/cand_a.junit.xml" in cmd
    assert "--rootdir=/tests" in cmd


def test_limits_validation_rejects_unsafe_values():
    with pytest.raises(SandboxSecurityError):
        SandboxLimits(user="0:0").validate()
    with pytest.raises(SandboxSecurityError):
        SandboxLimits(user="root").validate()
    with pytest.raises(SandboxSecurityError):
        SandboxLimits(cpus="0").validate()
    with pytest.raises(SandboxSecurityError):
        SandboxLimits(memory="unlimited").validate()
    with pytest.raises(SandboxSecurityError):
        SandboxLimits(pids_limit=0).validate()
    with pytest.raises(SandboxSecurityError):
        SandboxLimits(timeout_seconds=-1).validate()
    with pytest.raises(SandboxSecurityError):
        SandboxLimits(tmpfs_spec="/tmp:rw,size=64m").validate()


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "../secret",
        "tests/../../etc/passwd",
        "/etc/passwd",
        "C:\\Windows\\System32",
        "a\x00b",
    ],
)
def test_validate_safe_relative_path_blocks_traversal(bad_path: str):
    with pytest.raises(SandboxSecurityError):
        validate_safe_relative_path(bad_path)


def test_validate_mount_path_blocks_docker_socket_and_root():
    with pytest.raises(SandboxSecurityError):
        validate_mount_path(Path("/var/run/docker.sock"))
    with pytest.raises(SandboxSecurityError):
        validate_mount_path(Path(r"\\.\pipe\docker_engine"))
    root_path = Path(Path.cwd().anchor)
    with pytest.raises(SandboxSecurityError):
        validate_mount_path(root_path)


def test_validate_no_unsafe_symlinks_rejects_symlink_in_tree(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    fake_link = ws / "evil_link"
    fake_link.write_text("placeholder", encoding="utf-8")

    orig_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self == fake_link:
            return True
        return orig_is_symlink(self)

    with patch.object(Path, "is_symlink", _fake_is_symlink):
        with pytest.raises(SandboxSecurityError, match="Unsafe symlink"):
            validate_no_unsafe_symlinks(ws, reject_symlinks=True)


def test_rejects_reports_dir_equal_to_workspace(tmp_path: Path):
    ws, _, out = _make_workspace(tmp_path)
    cfg = SandboxRunConfig(workspace_dir=ws, output_dir=out)
    with pytest.raises(SandboxSecurityError, match="separate from workspace"):
        build_docker_run_command(
            cfg,
            container_name="proofshift-sbx-same-dir",
            reports_dir=ws,
            junit_filename="x.xml",
        )


def test_docker_unavailable_returns_structured_error_without_host_fallback(tmp_path: Path):
    ws, _, out = _make_workspace(tmp_path)
    cfg = SandboxRunConfig(workspace_dir=ws, output_dir=out, label="no_docker")

    with patch(
        "backend.services.sandbox.check_docker_available",
        return_value=DockerStatus(available=False, image_present=False, error="daemon down"),
    ):
        result = run_pytest_in_sandbox(cfg)

    assert result.status == "error"
    assert result.failure_kind == "infrastructure"
    assert "unavailable" in (result.failure_summary or "").lower()
    assert result.result_json_path and Path(result.result_json_path).exists()


def test_missing_runner_image_returns_structured_error(tmp_path: Path):
    ws, _, out = _make_workspace(tmp_path)
    cfg = SandboxRunConfig(workspace_dir=ws, output_dir=out, label="no_image")

    with patch(
        "backend.services.sandbox.check_docker_available",
        return_value=DockerStatus(available=True, image_present=False, server_version="29.5.3", error="image missing"),
    ):
        result = run_pytest_in_sandbox(cfg)

    assert result.status == "error"
    assert result.failure_kind == "infrastructure"
    assert "image" in (result.failure_summary or "").lower()


def test_mocked_timeout_kills_and_force_removes_container(tmp_path: Path):
    ws, _, out = _make_workspace(tmp_path)
    cfg = SandboxRunConfig(
        workspace_dir=ws,
        output_dir=out,
        label="mock_timeout",
        container_name="proofshift-sbx-mock-timeout",
        limits=SandboxLimits(timeout_seconds=1.0),
    )

    fake_proc = MagicMock()
    fake_proc.stdout = MagicMock()
    fake_proc.stdout.read.return_value = b""
    fake_proc.stderr = MagicMock()
    fake_proc.stderr.read.return_value = b""
    fake_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="docker", timeout=1.0), 0]

    with (
        patch(
            "backend.services.sandbox.check_docker_available",
            return_value=DockerStatus(available=True, image_present=True, server_version="29.5.3"),
        ),
        patch("backend.services.sandbox.subprocess.Popen", return_value=fake_proc),
        patch("backend.services.sandbox.force_remove_container", return_value=True) as mock_rm,
    ):
        result = run_pytest_in_sandbox(cfg)

    assert result.status == "timeout"
    assert result.failure_kind == "timeout"
    assert result.junit_xml_path is None
    assert mock_rm.call_count >= 1
    assert mock_rm.call_args_list[0].args[0] == "proofshift-sbx-mock-timeout"
    fake_proc.kill.assert_called_once()


def test_mocked_oom_exit_137_classified_clearly(tmp_path: Path):
    ws, _, out = _make_workspace(tmp_path)
    cfg = SandboxRunConfig(workspace_dir=ws, output_dir=out, label="mock_oom")

    fake_proc = MagicMock()
    fake_proc.stdout = MagicMock()
    fake_proc.stdout.read.return_value = b""
    fake_proc.stderr = MagicMock()
    fake_proc.stderr.read.side_effect = [b"Killed\n", b""]
    fake_proc.wait.return_value = 137

    with (
        patch(
            "backend.services.sandbox.check_docker_available",
            return_value=DockerStatus(available=True, image_present=True, server_version="29.5.3"),
        ),
        patch("backend.services.sandbox.subprocess.Popen", return_value=fake_proc),
        patch("backend.services.sandbox.force_remove_container", return_value=True),
    ):
        result = run_pytest_in_sandbox(cfg)

    assert result.status == "error"
    assert result.exit_code == 137
    assert result.failure_kind == "infrastructure"
    assert "137" in (result.failure_summary or "")


def test_extract_verified_junit_rejects_empty_oversized_and_symlink(tmp_path: Path):
    dest = tmp_path / "dest.xml"

    empty = tmp_path / "empty.xml"
    empty.write_bytes(b"")
    assert _extract_verified_junit(empty, dest, max_bytes=1024) is None

    big = tmp_path / "big.xml"
    big.write_bytes(b"<x/>" * 500)
    assert _extract_verified_junit(big, dest, max_bytes=100) is None

    valid = tmp_path / "valid.xml"
    valid.write_text("<testsuite tests='0'/>", encoding="utf-8")
    copied = _extract_verified_junit(valid, dest, max_bytes=1024)
    assert copied == dest and dest.exists()

    orig_is_symlink = Path.is_symlink
    with patch.object(Path, "is_symlink", lambda self: True if self == valid else orig_is_symlink(self)):
        assert _extract_verified_junit(valid, tmp_path / "dest2.xml", max_bytes=1024) is None


def test_generate_container_name_uses_prefix():
    name = generate_container_name("cand A/test")
    assert name.startswith("proofshift-sbx-")
    assert " " not in name and "/" not in name
