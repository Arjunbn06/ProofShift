"""Environment-driven configuration for ProofShift using pydantic-settings.

All secrets (GitHub token, SonarQube token) stay strictly inside the backend
process and are never passed to the Docker sandbox or agent code.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and optional `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "ProofShift Platform API"
    app_env: str = "development"
    log_level: str = "INFO"

    # Storage & paths
    database_url: str = "sqlite:///./runs/proofshift.db"
    runs_dir: Path = Path("runs")
    events_log_path: Path = Path("runs/events.jsonl")

    # Target codebase defaults (development fixture by default)
    target_repo_dir: Path = Path("benchmark/development/buggy")
    allowed_source_paths_csv: str = "src/pricing/"
    regression_target: str = "tests"
    pythonpath_subdir: str = "src"
    use_git_archive: bool = False
    dev_hidden_check_path: Path | None = Path("benchmark/development/hidden_checks/test_dev_hidden.py")
    expected_failure_reason: str = "AssertionError"

    # Docker sandbox settings
    execution_mode: str = "docker"  # "docker" or "trusted_host" (dev fixtures only!)
    docker_image: str = "proofshift-runner:latest"
    sandbox_cpus: str = "1.0"
    sandbox_memory: str = "512m"
    sandbox_pids_limit: int = 128
    sandbox_timeout_seconds: float = 60.0
    sandbox_max_output_bytes: int = 2 * 1024 * 1024

    # SonarQube Community Build settings
    sonar_enabled: bool = False
    sonar_url: str = "http://localhost:9000"
    sonar_token: str = ""
    sonar_scanner_image: str = "sonarsource/sonar-scanner-cli:latest"
    sonar_project_prefix: str = "proofshift"
    sonar_timeout_seconds: float = 180.0
    sonar_poll_interval_seconds: float = 2.0

    # GitHub REST API settings (DRY-RUN BY DEFAULT)
    github_publish_enabled: bool = False
    github_api_url: str = "https://api.github.com"
    github_token: str = ""
    github_repo: str = ""  # e.g. "owner/repo"
    github_base_branch: str = "main"

    # Worker & monitoring
    worker_enabled: bool = True
    worker_poll_interval_seconds: float = 1.0
    max_run_attempts: int = 2
    monitor_interval_seconds: float = 60.0
    cors_origins_csv: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Max patch guardrails
    max_changed_lines: int = 500
    max_modified_files: int = 10

    # Extra safety guard
    enable_dev_stub_agent: bool = False
    benchmark_mode: bool = False
    sonar_organization: str = ""
    sonar_base_key: str = ""
    sonar_candidate_key: str = ""

    @property
    def allowed_source_paths(self) -> list[str]:
        return [p.strip() for p in self.allowed_source_paths_csv.split(",") if p.strip()]

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_origins_csv.split(",") if o.strip()]

    # Convenience alias avoiding any accidental secret printing in reprs
    def redacted_summary(self) -> dict[str, object]:
        return {
            "app_env": self.app_env,
            "execution_mode": self.execution_mode,
            "docker_image": self.docker_image,
            "sonar_enabled": self.sonar_enabled,
            "sonar_url": self.sonar_url,
            "sonar_token_configured": bool(self.sonar_token),
            "github_publish_enabled": self.github_publish_enabled,
            "github_repo": self.github_repo or None,
            "github_token_configured": bool(self.github_token),
            "database_url": self.database_url,
            "runs_dir": str(self.runs_dir),
            "target_repo_dir": str(self.target_repo_dir),
            "allowed_source_paths": self.allowed_source_paths,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
