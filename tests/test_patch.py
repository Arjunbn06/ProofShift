"""Unit tests for Phase 7: backend/services/patch.py."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from backend.services.patch import (
    PatchValidationError,
    apply_patch_to_snapshot,
    parse_and_validate_diff,
    resolve_git_commit,
)

ROOT = Path(__file__).resolve().parent.parent
BUGGY_DIR = ROOT / "benchmark" / "development" / "buggy"
VALID_PATCH = ROOT / "benchmark" / "development" / "patches" / "valid_candidate.diff"
REGRESSION_PATCH = ROOT / "benchmark" / "development" / "patches" / "regression_candidate.diff"


def test_parse_valid_patch_counts_and_allowlist():
    diff = VALID_PATCH.read_text(encoding="utf-8")
    parsed = parse_and_validate_diff(diff, ["src/pricing/"])
    assert parsed.modified_files == ["src/pricing/calculator.py"]
    assert parsed.added_lines == 1
    assert parsed.removed_lines == 2
    assert parsed.changed_lines == 3
    assert len(parsed.sha256) == 64


@pytest.mark.parametrize(
    "bad_diff,match",
    [
        ("", "empty"),
        ("--- a/tests/test_calculator.py\n+++ b/tests/test_calculator.py\n@@ -1 +1 @@\n-a\n+b\n", "protected"),
        ("--- a/pyproject.toml\n+++ b/pyproject.toml\n@@ -1 +1 @@\n-a\n+b\n", "protected"),
        ("--- a/src/other/foo.py\n+++ b/src/other/foo.py\n@@ -1 +1 @@\n-a\n+b\n", "Unauthorized"),
        ("--- a/src/pricing/../../evil.py\n+++ b/src/pricing/../../evil.py\n@@ -1 +1 @@\n-a\n+b\n", "traversal"),
        ("--- a//etc/passwd\n+++ b//etc/passwd\n@@ -1 +1 @@\n-a\n+b\n", "Absolute"),
        ("diff --git a/src/pricing/link b/src/pricing/link\nnew file mode 120000\n@@ -0,0 +1 @@\n+x\n", "unsafe"),
        ("--- a/src/pricing/calculator.py\n+++ b/src/pricing/calculator.py\n@@ -1 +1 @@\n-a\n+b\n" + "+x\n" * 600, "max_changed_lines"),
        ("--- a/agents/red.py\n+++ b/agents/red.py\n@@ -1 +1 @@\n-a\n+b\n", "protected"),
    ],
)
def test_parse_and_validate_diff_rejects_unauthorized_or_unsafe_patches(bad_diff: str, match: str):
    with pytest.raises(PatchValidationError, match=match):
        parse_and_validate_diff(bad_diff, ["src/pricing/"])


def test_apply_patch_isolates_candidate_a_from_candidate_b_and_preserves_original(tmp_path: Path):
    orig_text = (BUGGY_DIR / "src" / "pricing" / "calculator.py").read_text(encoding="utf-8")

    res_a = apply_patch_to_snapshot(
        candidate_id="A",
        diff_path=VALID_PATCH,
        base_source_dir=BUGGY_DIR,
        snapshot_dir=tmp_path / "snap_a",
        artifact_dir=tmp_path / "art_a",
        allowed_source_paths=["src/pricing/"],
    )
    res_b = apply_patch_to_snapshot(
        candidate_id="B",
        diff_path=REGRESSION_PATCH,
        base_source_dir=BUGGY_DIR,
        snapshot_dir=tmp_path / "snap_b",
        artifact_dir=tmp_path / "art_b",
        allowed_source_paths=["src/pricing/"],
    )

    assert res_a.success is True
    assert res_b.success is True
    assert res_a.changed_lines == 3
    assert res_b.changed_lines == 7
    assert res_a.patch_sha256 != res_b.patch_sha256

    text_a = (res_a.snapshot_dir / "src" / "pricing" / "calculator.py").read_text(encoding="utf-8")
    text_b = (res_b.snapshot_dir / "src" / "pricing" / "calculator.py").read_text(encoding="utf-8")
    assert "if quantity < 0:" in text_a
    assert "if quantity <= 0:" in text_b
    # Original repository fixture must remain untouched.
    assert (BUGGY_DIR / "src" / "pricing" / "calculator.py").read_text(encoding="utf-8") == orig_text


def test_apply_invalid_patch_rejected_and_cleans_snapshot(tmp_path: Path):
    bad_patch = tmp_path / "bad.diff"
    bad_patch.write_text(
        "--- a/src/pricing/calculator.py\n"
        "+++ b/src/pricing/calculator.py\n"
        "@@ -1,3 +1,3 @@\n"
        " line that does not exist\n"
        "-old\n"
        "+new\n",
        encoding="utf-8",
    )
    snap = tmp_path / "snap_bad"
    res = apply_patch_to_snapshot(
        candidate_id="A",
        diff_path=bad_patch,
        base_source_dir=BUGGY_DIR,
        snapshot_dir=snap,
        artifact_dir=tmp_path / "art_bad",
        allowed_source_paths=["src/pricing/"],
    )
    assert res.success is False
    assert "git apply --check" in (res.error_reason or "")
    assert not snap.exists()


def test_git_archive_snapshot_resolves_base_sha(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    src = repo / "src" / "pricing"
    src.mkdir(parents=True)
    (src / "calculator.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    sha = resolve_git_commit(repo, head[:7])

    diff = tmp_path / "fix.diff"
    diff.write_text(
        "--- a/src/pricing/calculator.py\n"
        "+++ b/src/pricing/calculator.py\n"
        "@@ -1 +1 @@\n"
        "-x = 1\n"
        "+x = 2\n",
        encoding="utf-8",
    )
    res = apply_patch_to_snapshot(
        candidate_id="A",
        diff_path=diff,
        base_source_dir=repo,
        snapshot_dir=tmp_path / "git_snap",
        artifact_dir=tmp_path / "git_art",
        allowed_source_paths=["src/pricing/"],
        base_sha=sha[:7],
        use_git_archive=True,
    )
    assert res.success is True
    assert res.resolved_base_sha == sha
    assert (res.snapshot_dir / "src" / "pricing" / "calculator.py").read_text(encoding="utf-8") == "x = 2\n"


@pytest.mark.parametrize("header", ["diff --git a/" + "a"*50000, "--- a/\tdate", "+++ b/\tdate"])
def test_reject_malformed_headers(header):
    with pytest.raises(PatchValidationError):
        parse_and_validate_diff(header + "\n" + VALID_PATCH.read_text(), ["src/pricing/"])
