"""Automated tests for Phase 5: backend/services/runner.py."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from backend.services.runner import (
    PytestRunConfig,
    UntrustedHostExecutionError,
    parse_junit_xml,
    run_pytest_host,
)

ROOT = Path(__file__).resolve().parent.parent
DEV_BENCH = ROOT / "benchmark" / "development"
BUGGY_DIR = DEV_BENCH / "buggy"
CORRECT_DIR = DEV_BENCH / "correct"
REPRODUCER = DEV_BENCH / "reproducer" / "test_reproducer.py"


def test_refuses_host_execution_without_explicit_trust(tmp_path: Path):
    cfg = PytestRunConfig(
        target=CORRECT_DIR / "tests",
        output_dir=tmp_path / "out",
        label="untrusted",
        trusted_host_execution=False,
    )
    with pytest.raises(UntrustedHostExecutionError):
        run_pytest_host(cfg)


def test_passing_suite_and_persisted_artifacts(tmp_path: Path):
    out_dir = tmp_path / "artifacts"
    result = run_pytest_host(
        PytestRunConfig(
            target=CORRECT_DIR / "tests",
            pythonpath=CORRECT_DIR / "src",
            cwd=CORRECT_DIR,
            output_dir=out_dir,
            label="correct_regression",
            trusted_host_execution=True,
        )
    )

    assert result.status == "passed"
    assert result.exit_code == 0
    assert result.passed == 7
    assert result.failed == 0
    assert result.errored == 0
    assert result.skipped == 0
    assert result.collected == 7
    assert result.failure_kind == "none"
    assert result.failure_summary is None
    assert result.duration_seconds >= 0.0
    assert not result.output_truncated

    # Verify raw logs, JUnit XML, and structured JSON were persisted.
    assert result.stdout_path and Path(result.stdout_path).exists()
    assert result.stderr_path and Path(result.stderr_path).exists()
    assert result.junit_xml_path and Path(result.junit_xml_path).exists()
    assert result.result_json_path and Path(result.result_json_path).exists()

    saved = json.loads(Path(result.result_json_path).read_text(encoding="utf-8"))
    assert saved["status"] == "passed"
    assert saved["collected"] == 7

    # Verify contract schema key alignment (TestOutcome has additionalProperties: false).
    schema = json.loads((ROOT / "contracts" / "results.json").read_text(encoding="utf-8"))
    allowed_keys = set(schema["$defs"]["TestOutcome"]["properties"].keys())
    required_keys = set(schema["$defs"]["TestOutcome"]["required"])
    outcome = result.to_contract_outcome()
    assert required_keys.issubset(outcome.keys())
    assert set(outcome.keys()).issubset(allowed_keys)


def test_assertion_failure_distinguished_from_infrastructure_error(tmp_path: Path):
    result = run_pytest_host(
        PytestRunConfig(
            target=REPRODUCER,
            pythonpath=BUGGY_DIR / "src",
            cwd=BUGGY_DIR,
            output_dir=tmp_path / "out",
            label="buggy_repro",
            trusted_host_execution=True,
        )
    )

    assert result.status == "failed"
    assert result.exit_code == 1
    assert result.failed == 1
    assert result.collected == 1
    assert result.failure_kind == "assertion"
    assert result.failure_summary is not None
    assert "assert" in result.failure_summary.lower() or "AssertionError" in result.failure_summary
    assert any("test_tax_applied_after_discount" in t for t in result.failed_tests)


def test_non_assertion_runtime_error_classified_as_infrastructure(tmp_path: Path):
    test_file = tmp_path / "test_boom.py"
    test_file.write_text(
        "def test_crash():\n"
        "    raise RuntimeError('database unavailable')\n",
        encoding="utf-8",
    )
    result = run_pytest_host(
        PytestRunConfig(
            target=test_file,
            output_dir=tmp_path / "out",
            label="runtime_err",
            trusted_host_execution=True,
        )
    )

    assert result.status == "error"
    assert result.failure_kind == "infrastructure"
    assert result.failed == 1
    assert result.failure_summary is not None
    assert "RuntimeError" in result.failure_summary


def test_collection_error_handled(tmp_path: Path):
    test_file = tmp_path / "test_bad_import.py"
    test_file.write_text("import nonexistent_module_xyz_123\n", encoding="utf-8")
    result = run_pytest_host(
        PytestRunConfig(
            target=test_file,
            output_dir=tmp_path / "out",
            label="collect_err",
            trusted_host_execution=True,
        )
    )

    assert result.status == "error"
    assert result.failure_kind == "collection"
    assert result.errored >= 1 or result.collected == 0
    assert result.status != "passed"


def test_zero_collected_tests_never_treated_as_success(tmp_path: Path):
    test_file = tmp_path / "test_empty.py"
    test_file.write_text("# intentionally empty\n", encoding="utf-8")
    result = run_pytest_host(
        PytestRunConfig(
            target=test_file,
            output_dir=tmp_path / "out",
            label="empty",
            trusted_host_execution=True,
        )
    )

    assert result.status == "no_tests_collected"
    assert result.collected == 0
    assert result.passed == 0
    assert result.exit_code == 5


def test_all_skipped_tests_never_treated_as_success(tmp_path: Path):
    test_file = tmp_path / "test_all_skipped.py"
    test_file.write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='not implemented')\n"
        "def test_skip_me():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    result = run_pytest_host(
        PytestRunConfig(
            target=test_file,
            output_dir=tmp_path / "out",
            label="all_skipped",
            trusted_host_execution=True,
        )
    )

    assert result.status == "no_tests_collected"
    assert result.collected == 1
    assert result.skipped == 1
    assert result.passed == 0


def test_missing_test_target_returns_structured_error(tmp_path: Path):
    missing = tmp_path / "does_not_exist.py"
    result = run_pytest_host(
        PytestRunConfig(
            target=missing,
            output_dir=tmp_path / "out",
            label="missing_target",
            trusted_host_execution=True,
        )
    )

    assert result.status == "error"
    assert result.failure_kind == "infrastructure"
    assert result.exit_code is None
    assert result.result_json_path and Path(result.result_json_path).exists()


def test_timeout_enforced_and_reported(tmp_path: Path):
    test_file = tmp_path / "test_slow.py"
    test_file.write_text(
        "import time\n"
        "def test_sleeps_too_long():\n"
        "    time.sleep(15)\n",
        encoding="utf-8",
    )
    result = run_pytest_host(
        PytestRunConfig(
            target=test_file,
            output_dir=tmp_path / "out",
            label="timeout_case",
            timeout_seconds=1.5,
            trusted_host_execution=True,
        )
    )

    assert result.status == "timeout"
    assert result.failure_kind == "timeout"
    assert result.exit_code is None
    assert result.duration_seconds < 12.0


def test_output_capture_truncation(tmp_path: Path):
    test_file = tmp_path / "test_noisy.py"
    test_file.write_text(
        "def test_prints_lots():\n"
        "    print('X' * 50000)\n"
        "    assert True\n",
        encoding="utf-8",
    )
    result = run_pytest_host(
        PytestRunConfig(
            target=test_file,
            output_dir=tmp_path / "out",
            label="noisy",
            extra_args=("-s",),
            max_output_bytes=4096,
            trusted_host_execution=True,
        )
    )

    assert result.status == "passed"
    assert result.output_truncated is True
    assert result.stdout_path is not None
    assert len(Path(result.stdout_path).read_bytes()) < 5000


def test_host_credentials_not_leaked_to_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_super_secret_should_not_leak")
    monkeypatch.setenv("SONAR_TOKEN", "squ_super_secret_should_not_leak")
    assert os.environ["GITHUB_TOKEN"] == "ghp_super_secret_should_not_leak"

    test_file = tmp_path / "test_no_secrets.py"
    test_file.write_text(
        "import os\n"
        "def test_tokens_stripped():\n"
        "    assert 'GITHUB_TOKEN' not in os.environ\n"
        "    assert 'SONAR_TOKEN' not in os.environ\n",
        encoding="utf-8",
    )
    result = run_pytest_host(
        PytestRunConfig(
            target=test_file,
            output_dir=tmp_path / "out",
            label="env_sanitization",
            trusted_host_execution=True,
        )
    )

    assert result.status == "passed"
    assert result.passed == 1


def test_parse_junit_xml_handles_missing_and_corrupt_files(tmp_path: Path):
    missing_parsed = parse_junit_xml(tmp_path / "missing.xml")
    assert missing_parsed.available is False
    assert missing_parsed.parse_error is not None

    corrupt = tmp_path / "corrupt.xml"
    corrupt.write_text("<testsuite><broken", encoding="utf-8")
    corrupt_parsed = parse_junit_xml(corrupt)
    assert corrupt_parsed.available is False
    assert corrupt_parsed.parse_error is not None
