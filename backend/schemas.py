"""Pydantic request and response schemas aligned with contracts/run.json."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

LifecycleStatus = Literal["queued", "running", "testing", "verified", "rejected", "error"]
CandidateLiteral = Literal["A", "B"]


class RunCreateRequest(BaseModel):
    case_id: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
    base_sha: str = Field(..., min_length=4, max_length=64, pattern=r"^[0-9a-fA-F]+$")
    seed: int = Field(..., ge=0)


class RunCreateResponse(BaseModel):
    run_id: str
    status: LifecycleStatus
    idempotent_replay: bool = False


class RunStatusResponse(BaseModel):
    status: LifecycleStatus
    attempt: int = Field(..., ge=0)
    candidate: CandidateLiteral | None = None
    # Proposed non-breaking extensions (documented in contracts/README.md)
    run_id: str | None = None
    case_id: str | None = None
    base_sha: str | None = None
    seed: int | None = None
    reason: str | None = None
    winning_candidate: CandidateLiteral | None = None
    duration_seconds: float | None = None
    pr_url: str | None = None
    pr_number: int | None = None
    pr_status: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class RunListItem(BaseModel):
    run_id: str
    case_id: str
    base_sha: str
    seed: int
    status: LifecycleStatus
    attempt: int
    candidate: CandidateLiteral | None = None
    winning_candidate: CandidateLiteral | None = None
    reason: str | None = None
    duration_seconds: float | None = None
    pr_url: str | None = None
    pr_number: int | None = None
    pr_status: str | None = None
    created_at: datetime
    updated_at: datetime


class HealthResponse(BaseModel):
    status: str
    database: str
    docker_available: bool
    docker_image_present: bool
    docker_server_version: str | None = None
    execution_mode: str
    sonar_enabled: bool
    sonar_status: str
    github_publish_enabled: bool
    worker_running: bool
    details: dict[str, Any] = Field(default_factory=dict)
