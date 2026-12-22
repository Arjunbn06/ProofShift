"""LIVE Docker integration tests for Phase 6: backend/services/sandbox.py.

These tests launch REAL disposable containers using Docker Desktop and the
`proofshift-runner:latest` image built from `Dockerfile.runner`.

Run explicitly with:
    .\\.venv\\Scripts\\python.exe -m pytest tests/test_sandbox_integration.py -v -m docker_integration
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from backend.services.sandbox import (
    CONTAINER_LABEL_KEY,
    CONTAINER_LABEL_VALUE,
    DEFAULT_RUNNER_IMAGE,
    SandboxLimits,
    SandboxRunConfig,
    check_docker_available,
    run_pytest_in_sandbox,
)

ROOT = Path(__file__).resolve().parent.parent
DEV_BENCH = ROOT / "benchmark" / "development"
BUGGY_DIR = DEV_BENCH / "buggy"
CORRECT_DIR = DEV_BENCH / "correct"
REPRODUCER = DEV_BENCH / "reproducer" / "test_reproducer.py"

pytestmark = pytest.mark.docker_integration


def _list_sandbox_containers() -> list[str]:
    proc = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label={CONTAINER_LABEL_KEY}={CONTAINER_LABEL_VALUE}",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


@pytest.fixture(scope="module", autouse=True)
def _require_live_docker():
    status = check_docker_available(DEFAULT_RUNNER_IMAGE)
    if not status.available:
        pytest.fail(f"Live Docker daemon required for integration tests: {status.error}")
    if not status.image_present:
        pytest.fail(f"Runner image required for integration tests: {status.error}")


def test_live_security_controls_inside_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_live_secret_must_not_enter_container")
    monkeypatch.setenv("SONAR_TOKEN", "squ_live_secret_must_not_enter_container")

    ws = tmp_path / "ws"
    ws.mkdir()
    test_file = ws / "test_security.py"
    test_file.write_text(
        """
import os
import pathlib
import socket
import errno
import pytest


def test_runs_as_non_root_runner_uid():
    assert os.getuid() == 10001
    assert os.geteuid() == 10001
    assert os.getgid() == 10001


def test_network_is_disabled():
    with pytest.raises(OSError):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2)
        try:
            sock.connect(("1.1.1.1", 443))
        finally:
            sock.close()


def test_capabilities_dropped_and_no_new_privs():
    status_text = pathlib.Path("/proc/self/status").read_text(encoding="utf-8")
    values = {}
    for line in status_text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            values[k.strip()] = v.strip()
    assert values["CapEff"] == "0000000000000000"
    assert values["CapPrm"] == "0000000000000000"
    assert values["CapBnd"] == "0000000000000000"
    assert values["NoNewPrivs"] == "1"


def test_root_and_workspace_are_read_only_and_tmp_is_noexec_writable():
    with pytest.raises(OSError) as root_err:
        pathlib.Path("/should_fail_root").write_text("x", encoding="utf-8")
    assert root_err.value.errno in (errno.EROFS, errno.EACCES)

    with pytest.raises(OSError) as ws_err:
        pathlib.Path("/workspace/should_fail_ws").write_text("x", encoding="utf-8")
    assert ws_err.value.errno in (errno.EROFS, errno.EACCES)

    tmp_probe = pathlib.Path("/tmp/writable_ok.txt")
    tmp_probe.write_text("ok", encoding="utf-8")
    assert tmp_probe.read_text(encoding="utf-8") == "ok"

    mounts = pathlib.Path("/proc/mounts").read_text(encoding="utf-8")
    tmp_mounts = [line for line in mounts.splitlines() if line.split()[1] == "/tmp"]
    assert tmp_mounts and "noexec" in tmp_mounts[0] and "nosuid" in tmp_mounts[0]


def test_no_docker_socket_and_no_host_credentials():
    assert not pathlib.Path("/var/run/docker.sock").exists()
    assert "GITHUB_TOKEN" not in os.environ
    assert "SONAR_TOKEN" not in os.environ


def test_cgroup_resource_limits_enforced():
    mem_max = pathlib.Path("/sys/fs/cgroup/memory.max").read_text(encoding="utf-8").strip()
    assert mem_max.isdigit()
    assert int(mem_max) == 256 * 1024 * 1024

    pids_max = pathlib.Path("/sys/fs/cgroup/pids.max").read_text(encoding="utf-8").strip()
    assert pids_max.isdigit()
    assert int(pids_max) == 64

    cpu_max = pathlib.Path("/sys/fs/cgroup/cpu.max").read_text(encoding="utf-8").strip()
    quota_str, period_str = cpu_max.split()
    assert quota_str.isdigit() and period_str.isdigit()
    assert abs((int(quota_str) / int(period_str)) - 1.0) < 0.05
""",
        encoding="utf-8",
    )

    result = run_pytest_in_sandbox(
        SandboxRunConfig(
            workspace_dir=ws,
            output_dir=tmp_path / "out",
            target_path="test_security.py",
            pythonpath_subdir=None,
            label="live_security",
            limits=SandboxLimits(
                cpus="1.0",
                memory="256m",
                pids_limit=64,
                timeout_seconds=30.0,
            ),
        )
    )

    assert result.status == "passed", f"{result.failure_summary}\nstdout:\n{Path(result.stdout_path).read_text() if result.stdout_path else ''}"
    assert result.passed == 6
    assert result.failed == 0
    assert _list_sandbox_containers() == []


def test_live_dev_benchmark_buggy_and_correct_in_sandbox(tmp_path: Path):
    # Buggy revision with read-only mounted reproducer must fail with AssertionError.
    buggy_res = run_pytest_in_sandbox(
        SandboxRunConfig(
            workspace_dir=BUGGY_DIR,
            output_dir=tmp_path / "out_buggy",
            test_mount_path=REPRODUCER,
            pythonpath_subdir="src",
            label="live_buggy_repro",
        )
    )
    assert buggy_res.status == "failed"
    assert buggy_res.failure_kind == "assertion"
    assert buggy_res.failed == 1
    assert buggy_res.collected == 1

    # Correct revision with identical read-only reproducer must pass.
    correct_repro = run_pytest_in_sandbox(
        SandboxRunConfig(
            workspace_dir=CORRECT_DIR,
            output_dir=tmp_path / "out_correct_repro",
            test_mount_path=REPRODUCER,
            pythonpath_subdir="src",
            label="live_correct_repro",
        )
    )
    assert correct_repro.status == "passed"
    assert correct_repro.passed == 1

    # Correct revision regression suite (7 tests) must pass inside sandbox.
    correct_reg = run_pytest_in_sandbox(
        SandboxRunConfig(
            workspace_dir=CORRECT_DIR,
            output_dir=tmp_path / "out_correct_reg",
            target_path="tests",
            pythonpath_subdir="src",
            label="live_correct_reg",
            measure_coverage=True,
        )
    )
    assert correct_reg.status == "passed"
    assert correct_reg.passed == 7

    from shutil import copytree
    from xml.etree import ElementTree
    from backend.services.verifier import _copy_coverage

    snapshot = tmp_path / "scanner-input"
    copytree(CORRECT_DIR, snapshot)
    _copy_coverage(tmp_path / "out_correct_reg", snapshot)
    report = ElementTree.parse(snapshot / "coverage.xml")
    assert int(report.getroot().attrib["branches-valid"]) > 0
    source_roots = [source.text for source in report.findall("./sources/source")]
    assert all(root and not Path(root).is_absolute() for root in source_roots)
    calculator = report.find(".//class[@name='calculator.py']")
    assert calculator is not None
    assert any((snapshot / root / calculator.attrib["filename"]).is_file()
               for root in source_roots)
    assert int(calculator.find("./lines/line").attrib["hits"]) > 0
    assert _list_sandbox_containers() == []


def test_live_timeout_terminates_and_removes_container(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_hang.py").write_text(
        "import time\n"
        "def test_hang():\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )

    result = run_pytest_in_sandbox(
        SandboxRunConfig(
            workspace_dir=ws,
            output_dir=tmp_path / "out",
            target_path="test_hang.py",
            pythonpath_subdir=None,
            label="live_timeout",
            limits=SandboxLimits(timeout_seconds=2.5),
        )
    )

    assert result.status == "timeout"
    assert result.failure_kind == "timeout"
    assert result.exit_code is None
    assert result.junit_xml_path is None
    assert result.duration_seconds < 15.0
    assert _list_sandbox_containers() == []


def test_live_output_truncation_in_sandbox(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_noisy.py").write_text(
        "def test_spam():\n"
        "    print('Z' * 60000)\n"
        "    assert True\n",
        encoding="utf-8",
    )

    result = run_pytest_in_sandbox(
        SandboxRunConfig(
            workspace_dir=ws,
            output_dir=tmp_path / "out",
            target_path="test_noisy.py",
            pythonpath_subdir=None,
            label="live_noisy",
            extra_args=("-s",),
            limits=SandboxLimits(max_output_bytes=4096, timeout_seconds=20.0),
        )
    )

    assert result.status == "passed"
    assert result.output_truncated is True
    assert result.stdout_path is not None
    assert len(Path(result.stdout_path).read_bytes()) < 5000
    assert _list_sandbox_containers() == []
