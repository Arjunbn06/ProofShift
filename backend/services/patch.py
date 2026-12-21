"""Safe Git diff validation and isolated snapshot patch application service.

Requirements enforced:
- Validates unified diffs strictly against an explicit `allowed_source_paths` allowlist
  (never relies solely on a blacklist).
- Rejects modifications to tests, hidden benchmark data, infrastructure, and config files.
- Rejects absolute paths, Windows drive letters, path traversal (`..`), NUL bytes,
  git binary/submodule/symlink mode changes, and `/dev/null` escapes outside allowlist.
- Resolves and validates requested `base_sha` when creating snapshots from a Git repo.
- Creates an independent temporary source snapshot for each candidate so candidate A
  can never affect candidate B and the original repository is never mutated.
- Validates patches with `git apply --check` before applying with `git apply`.
- Records added lines, removed lines, total changed lines, modified files, SHA-256 hash,
  and persists both the original diff and normalized applied diff.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from backend.services.sandbox import SandboxSecurityError, validate_no_unsafe_symlinks

# Defense-in-depth denylist applied *in addition to* the explicit allowlist.
_FORBIDDEN_SEGMENT_NAMES = frozenset(
    {
        ".git",
        ".github",
        ".env",
        "tests",
        "test",
        "hidden_checks",
        "benchmark",
        "contracts",
        "infra",
        "infrastructure",
        "agents",
        "memory",
        "orchestration",
    }
)
_FORBIDDEN_EXACT_NAMES = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "pytest.ini",
        "tox.ini",
        "conftest.py",
        "dockerfile",
        "dockerfile.runner",
        "docker-compose.yml",
        "docker-compose.yaml",
        "requirements.txt",
        ".gitignore",
    }
)
_FORBIDDEN_FILE_PATTERNS = (
    re.compile(r"(^|/)test_[^/]*\.py$"),
    re.compile(r"(^|/)[^/]*_test\.py$"),
    re.compile(r"(^|/)\.env($|\.)"),
    re.compile(r"\.(pem|key)$", re.IGNORECASE),
)

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")
_OLD_FILE_RE = re.compile(r"^---\s+(?:a/)?(.+?)(?:\t.*)?$")
_NEW_FILE_RE = re.compile(r"^\+\+\+\s+(?:b/)?(.+?)(?:\t.*)?$")
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_UNSAFE_MODE_RE = re.compile(r"^(?:new|old|deleted|new file) mode\s+120000\b|^GIT binary patch\b|^Subproject commit\b")


class PatchValidationError(ValueError):
    """Raised when a patch fails safety, format, allowlist, or git apply checks."""


@dataclass(frozen=True)
class ParsedDiff:
    """Metadata extracted from a unified diff."""

    modified_files: list[str]
    added_lines: int
    removed_lines: int
    changed_lines: int
    sha256: str


@dataclass
class PatchApplyResult:
    """Outcome of validating and applying a candidate patch to an isolated snapshot."""

    success: bool
    candidate_id: str
    snapshot_dir: Path | None
    modified_files: list[str] = field(default_factory=list)
    added_lines: int = 0
    removed_lines: int = 0
    changed_lines: int = 0
    patch_sha256: str | None = None
    original_diff_path: str | None = None
    applied_diff_path: str | None = None
    patch_apply_log_path: str | None = None
    resolved_base_sha: str | None = None
    error_reason: str | None = None


def compute_sha256(content: str | bytes) -> str:
    data = content.encode("utf-8") if isinstance(content, str) else content
    return hashlib.sha256(data).hexdigest()


def _normalize_diff_path(raw: str) -> str:
    cleaned = raw.strip().strip('"')
    if "\x00" in cleaned:
        raise PatchValidationError(f"NUL byte in patch path: {raw!r}")
    cleaned = cleaned.replace("\\", "/")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise PatchValidationError(f"Absolute path forbidden in patch: {raw!r}")
    pure = PurePosixPath(cleaned)
    if any(part == ".." for part in pure.parts):
        raise PatchValidationError(f"Path traversal forbidden in patch: {raw!r}")
    if str(pure) in ("", "."):
        raise PatchValidationError(f"Empty or root path forbidden in patch: {raw!r}")
    return pure.as_posix()


def _is_forbidden_path(rel_posix: str) -> str | None:
    lowered = rel_posix.lower()
    parts = lowered.split("/")
    for part in parts[:-1]:
        if part in _FORBIDDEN_SEGMENT_NAMES:
            return f"Path modifies protected directory '{part}': {rel_posix}"
    filename = parts[-1]
    if filename in _FORBIDDEN_EXACT_NAMES:
        return f"Path modifies protected configuration/infrastructure file: {rel_posix}"
    for pattern in _FORBIDDEN_FILE_PATTERNS:
        if pattern.search(lowered):
            return f"Path matches protected test/secret pattern: {rel_posix}"
    return None


def _matches_allowlist(rel_posix: str, allowed_source_paths: tuple[str, ...] | list[str]) -> bool:
    if not allowed_source_paths:
        return False
    for raw_allowed in allowed_source_paths:
        allowed = raw_allowed.strip().replace("\\", "/").lstrip("./")
        if not allowed:
            continue
        if allowed.endswith("/"):
            prefix = allowed.rstrip("/")
            if rel_posix.startswith(prefix + "/"):
                return True
        else:
            if rel_posix == allowed or rel_posix.startswith(allowed + "/"):
                return True
    return False


def parse_and_validate_diff(
    diff_text: str,
    allowed_source_paths: tuple[str, ...] | list[str],
    *,
    max_changed_lines: int = 500,
    max_modified_files: int = 10,
) -> ParsedDiff:
    """Parse a unified diff and enforce allowlist, path safety, and change-size bounds."""
    if not diff_text or not diff_text.strip():
        raise PatchValidationError("Patch diff is empty")
    if not allowed_source_paths:
        raise PatchValidationError("allowed_source_paths allowlist must be non-empty")

    files_seen: list[str] = []
    added = 0
    removed = 0
    in_hunk = False

    lines = diff_text.splitlines()
    for line in lines:
        if _UNSAFE_MODE_RE.match(line):
            raise PatchValidationError(f"Unsupported or unsafe diff directive: {line!r}")

        git_match = _DIFF_HEADER_RE.match(line)
        if git_match:
            in_hunk = False
            left, right = git_match.group(1), git_match.group(2)
            for p in (left, right):
                if p != "/dev/null":
                    norm = _normalize_diff_path(p)
                    if norm not in files_seen:
                        files_seen.append(norm)
            continue

        if line.startswith("--- "):
            in_hunk = False
            m = _OLD_FILE_RE.match(line)
            if not m:
                raise PatchValidationError(f"Malformed --- header: {line!r}")
            raw_path = m.group(1).strip()
            if raw_path != "/dev/null":
                norm = _normalize_diff_path(raw_path)
                if norm not in files_seen:
                    files_seen.append(norm)
            continue

        if line.startswith("+++ "):
            in_hunk = False
            m = _NEW_FILE_RE.match(line)
            if not m:
                raise PatchValidationError(f"Malformed +++ header: {line!r}")
            raw_path = m.group(1).strip()
            if raw_path != "/dev/null":
                norm = _normalize_diff_path(raw_path)
                if norm not in files_seen:
                    files_seen.append(norm)
            continue

        if line.startswith("@@ "):
            in_hunk = True
            continue

        if in_hunk:
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1

    if not files_seen:
        raise PatchValidationError("No target files found in unified diff")
    if added + removed == 0:
        raise PatchValidationError("Diff contains no added or removed lines")
    if len(files_seen) > max_modified_files:
        raise PatchValidationError(
            f"Patch modifies too many files ({len(files_seen)} > {max_modified_files})"
        )

    changed_lines = added + removed
    if changed_lines > max_changed_lines:
        raise PatchValidationError(
            f"Patch exceeds max_changed_lines ({changed_lines} > {max_changed_lines})"
        )

    for rel_path in files_seen:
        forbidden = _is_forbidden_path(rel_path)
        if forbidden:
            raise PatchValidationError(forbidden)
        if not _matches_allowlist(rel_path, allowed_source_paths):
            raise PatchValidationError(
                f"Unauthorized file outside allowed_source_paths {list(allowed_source_paths)}: {rel_path}"
            )

    return ParsedDiff(
        modified_files=files_seen,
        added_lines=added,
        removed_lines=removed,
        changed_lines=changed_lines,
        sha256=compute_sha256(diff_text),
    )


def resolve_git_commit(repo_dir: Path, base_sha: str) -> str:
    """Resolve and verify a Git commit SHA inside `repo_dir`."""
    if not _GIT_SHA_RE.match(base_sha.strip()):
        raise PatchValidationError(f"Invalid Git commit SHA format: {base_sha!r}")
    res = subprocess.run(
        ["git", "rev-parse", "--verify", f"{base_sha.strip()}^{{commit}}"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        raise PatchValidationError(
            f"Could not resolve base commit {base_sha!r} in {repo_dir}: {(res.stderr or res.stdout).strip()}"
        )
    return res.stdout.strip()


def create_snapshot_from_directory(
    source_dir: Path,
    snapshot_dir: Path,
    *,
    subdir: str | None = None,
) -> Path:
    """Copy a directory tree (without .git/.venv/__pycache__) into a fresh isolated snapshot."""
    if snapshot_dir.exists():
        shutil.rmtree(snapshot_dir)
    ignore = shutil.ignore_patterns(".git", ".venv", "__pycache__", ".pytest_cache", "node_modules")
    src = source_dir / subdir if subdir else source_dir
    if not src.exists():
        raise PatchValidationError(f"Source directory does not exist: {src}")
    shutil.copytree(src, snapshot_dir, ignore=ignore, symlinks=True)
    try:
        validate_no_unsafe_symlinks(snapshot_dir, reject_symlinks=True)
    except SandboxSecurityError as exc:
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        raise PatchValidationError(str(exc)) from exc
    return snapshot_dir


def create_snapshot_from_git_commit(
    repo_dir: Path,
    base_sha: str,
    snapshot_dir: Path,
) -> tuple[Path, str]:
    """Export an immutable Git commit into a fresh isolated directory using `git archive`."""
    resolved = resolve_git_commit(repo_dir, base_sha)
    if snapshot_dir.exists():
        shutil.rmtree(snapshot_dir)
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    archive_path = snapshot_dir.parent / f".{snapshot_dir.name}.tar"
    try:
        archive = subprocess.run(
            ["git", "archive", "--format=tar", f"--output={archive_path}", resolved],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if archive.returncode != 0:
            raise PatchValidationError(f"git archive failed for {resolved}: {archive.stderr.strip()}")

        import tarfile

        resolved_root = snapshot_dir.resolve()
        with tarfile.open(archive_path, "r:") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk():
                    raise PatchValidationError(f"Refusing archive entry with symlink/hardlink: {member.name}")
                dest = (resolved_root / member.name).resolve()
                try:
                    dest.relative_to(resolved_root)
                except ValueError as exc:
                    raise PatchValidationError(f"Archive path traversal rejected: {member.name}") from exc
            tf.extractall(path=resolved_root, filter="data")
    finally:
        if archive_path.exists():
            archive_path.unlink(missing_ok=True)

    return snapshot_dir, resolved


def apply_patch_to_snapshot(
    *,
    candidate_id: str,
    diff_path: Path,
    base_source_dir: Path,
    snapshot_dir: Path,
    artifact_dir: Path,
    allowed_source_paths: tuple[str, ...] | list[str],
    base_sha: str | None = None,
    use_git_archive: bool = False,
    max_changed_lines: int = 500,
    max_modified_files: int = 10,
) -> PatchApplyResult:
    """Validate and apply a candidate patch to a brand-new isolated snapshot directory."""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    log_path = artifact_dir / "patch_apply.log"
    orig_diff_dest = artifact_dir / "original.diff"
    applied_diff_dest = artifact_dir / "applied.diff"

    log_lines: list[str] = [f"Candidate: {candidate_id}", f"Source diff: {diff_path}"]

    if not diff_path.exists() or not diff_path.is_file():
        reason = f"Candidate patch file not found: {diff_path}"
        log_lines.append(f"ERROR: {reason}")
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        return PatchApplyResult(
            success=False,
            candidate_id=candidate_id,
            snapshot_dir=None,
            patch_apply_log_path=str(log_path),
            error_reason=reason,
        )

    diff_text = diff_path.read_text(encoding="utf-8", errors="replace")
    orig_diff_dest.write_text(diff_text, encoding="utf-8", newline="\n")

    try:
        parsed = parse_and_validate_diff(
            diff_text,
            allowed_source_paths,
            max_changed_lines=max_changed_lines,
            max_modified_files=max_modified_files,
        )
    except PatchValidationError as exc:
        reason = f"Patch validation rejected: {exc}"
        log_lines.append(f"REJECTED: {reason}")
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        return PatchApplyResult(
            success=False,
            candidate_id=candidate_id,
            snapshot_dir=None,
            patch_sha256=compute_sha256(diff_text),
            original_diff_path=str(orig_diff_dest),
            patch_apply_log_path=str(log_path),
            error_reason=reason,
        )

    resolved_sha: str | None = None
    try:
        if use_git_archive and base_sha:
            _, resolved_sha = create_snapshot_from_git_commit(base_source_dir, base_sha, snapshot_dir)
            log_lines.append(f"Resolved base_sha: {resolved_sha}")
        else:
            create_snapshot_from_directory(base_source_dir, snapshot_dir)
            log_lines.append(f"Copied base directory: {base_source_dir}")
    except PatchValidationError as exc:
        reason = f"Snapshot creation failed: {exc}"
        log_lines.append(f"ERROR: {reason}")
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        return PatchApplyResult(
            success=False,
            candidate_id=candidate_id,
            snapshot_dir=None,
            patch_sha256=parsed.sha256,
            original_diff_path=str(orig_diff_dest),
            patch_apply_log_path=str(log_path),
            error_reason=reason,
        )

    # Validate patch cleanly with `git apply --check` before modifying snapshot.
    check_proc = subprocess.run(
        ["git", "apply", "--check", "--unsafe-paths", str(orig_diff_dest.resolve())],
        cwd=str(snapshot_dir),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    log_lines.append(f"git apply --check rc={check_proc.returncode}")
    if check_proc.stderr.strip():
        log_lines.append(check_proc.stderr.strip())

    if check_proc.returncode != 0:
        reason = f"git apply --check failed: {(check_proc.stderr or check_proc.stdout).strip()}"
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        return PatchApplyResult(
            success=False,
            candidate_id=candidate_id,
            snapshot_dir=None,
            modified_files=parsed.modified_files,
            added_lines=parsed.added_lines,
            removed_lines=parsed.removed_lines,
            changed_lines=parsed.changed_lines,
            patch_sha256=parsed.sha256,
            original_diff_path=str(orig_diff_dest),
            patch_apply_log_path=str(log_path),
            resolved_base_sha=resolved_sha,
            error_reason=reason,
        )

    apply_proc = subprocess.run(
        ["git", "apply", "--unsafe-paths", str(orig_diff_dest.resolve())],
        cwd=str(snapshot_dir),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    log_lines.append(f"git apply rc={apply_proc.returncode}")
    if apply_proc.stderr.strip():
        log_lines.append(apply_proc.stderr.strip())

    if apply_proc.returncode != 0:
        reason = f"git apply failed: {(apply_proc.stderr or apply_proc.stdout).strip()}"
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        return PatchApplyResult(
            success=False,
            candidate_id=candidate_id,
            snapshot_dir=None,
            modified_files=parsed.modified_files,
            added_lines=parsed.added_lines,
            removed_lines=parsed.removed_lines,
            changed_lines=parsed.changed_lines,
            patch_sha256=parsed.sha256,
            original_diff_path=str(orig_diff_dest),
            patch_apply_log_path=str(log_path),
            resolved_base_sha=resolved_sha,
            error_reason=reason,
        )

    # Save applied diff copy and verify snapshot remains symlink-free.
    applied_diff_dest.write_text(diff_text, encoding="utf-8", newline="\n")
    try:
        validate_no_unsafe_symlinks(snapshot_dir, reject_symlinks=True)
    except SandboxSecurityError as exc:
        reason = f"Post-patch symlink check failed: {exc}"
        log_lines.append(f"REJECTED: {reason}")
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        shutil.rmtree(snapshot_dir, ignore_errors=True)
        return PatchApplyResult(
            success=False,
            candidate_id=candidate_id,
            snapshot_dir=None,
            patch_sha256=parsed.sha256,
            original_diff_path=str(orig_diff_dest),
            patch_apply_log_path=str(log_path),
            resolved_base_sha=resolved_sha,
            error_reason=reason,
        )

    log_lines.append(
        f"APPLIED: files={parsed.modified_files} added={parsed.added_lines} "
        f"removed={parsed.removed_lines} changed={parsed.changed_lines} sha256={parsed.sha256}"
    )
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    return PatchApplyResult(
        success=True,
        candidate_id=candidate_id,
        snapshot_dir=snapshot_dir,
        modified_files=parsed.modified_files,
        added_lines=parsed.added_lines,
        removed_lines=parsed.removed_lines,
        changed_lines=parsed.changed_lines,
        patch_sha256=parsed.sha256,
        original_diff_path=str(orig_diff_dest),
        applied_diff_path=str(applied_diff_dest),
        patch_apply_log_path=str(log_path),
        resolved_base_sha=resolved_sha,
    )
