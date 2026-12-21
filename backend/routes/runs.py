"""Run lifecycle endpoints implementing the shared ProofShift contract."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.models import Event, PullRequest, Run
from backend.schemas import RunCreateRequest, RunCreateResponse, RunListItem, RunStatusResponse
from backend.services.verifier import stage_dev_stub_artifacts

router = APIRouter(prefix="/runs", tags=["runs"])


def _next_run_id(session: Session) -> str:
    count = session.execute(select(func.count(Run.id))).scalar_one()
    seq = int(count) + 1
    while True:
        candidate_id = f"R{seq:02d}"
        exists = session.execute(select(Run.id).where(Run.run_id == candidate_id)).first()
        if exists is None:
            return candidate_id
        seq += 1


def _latest_pr_for_run(session: Session, run_pk: int) -> PullRequest | None:
    return (
        session.execute(
            select(PullRequest)
            .where(PullRequest.run_pk == run_pk)
            .order_by(PullRequest.id.desc())
        )
        .scalars()
        .first()
    )


@router.post("", response_model=RunCreateResponse, status_code=status.HTTP_201_CREATED)
def create_run(payload: RunCreateRequest, request: Request) -> RunCreateResponse:
    """Create a verification run idempotently by `(case_id, base_sha, seed)`."""
    session_factory = request.app.state.session_factory
    event_logger = request.app.state.event_logger
    settings = request.app.state.settings

    with session_factory() as session:
        existing = session.execute(
            select(Run).where(
                Run.case_id == payload.case_id,
                Run.base_sha == payload.base_sha,
                Run.seed == payload.seed,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return RunCreateResponse(
                run_id=existing.run_id,
                status=existing.status,  # type: ignore[arg-type]
                idempotent_replay=True,
            )

        run_id = _next_run_id(session)
        run = Run(
            run_id=run_id,
            case_id=payload.case_id,
            base_sha=payload.base_sha,
            seed=payload.seed,
            status="queued",
            attempt=0,
            candidate=None,
        )
        session.add(run)
        try:
            session.flush()
            session.add(
                Event(
                    run_pk=run.id,
                    run_id=run.run_id,
                    stage="queued",
                    outcome="queued",
                    attempt=0,
                )
            )
            session.commit()
        except IntegrityError:
            session.rollback()
            raced = session.execute(
                select(Run).where(
                    Run.case_id == payload.case_id,
                    Run.base_sha == payload.base_sha,
                    Run.seed == payload.seed,
                )
            ).scalar_one()
            return RunCreateResponse(
                run_id=raced.run_id,
                status=raced.status,  # type: ignore[arg-type]
                idempotent_replay=True,
            )

        (settings.runs_dir / run_id).mkdir(parents=True, exist_ok=True)
        event_logger.log_event(
            run_id=run_id,
            case_id=payload.case_id,
            stage="queued",
            outcome="queued",
            attempt=0,
        )
        return RunCreateResponse(
            run_id=run_id,
            status="queued",
            idempotent_replay=False,
        )


@router.get("", response_model=list[RunListItem])
def list_runs(request: Request) -> list[RunListItem]:
    """Return all recorded runs ordered newest first."""
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        runs = (
            session.execute(select(Run).order_by(Run.id.desc()))
            .scalars()
            .all()
        )
        items: list[RunListItem] = []
        for r in runs:
            pr = _latest_pr_for_run(session, r.id)
            items.append(
                RunListItem(
                    run_id=r.run_id,
                    case_id=r.case_id,
                    base_sha=r.base_sha,
                    seed=r.seed,
                    status=r.status,  # type: ignore[arg-type]
                    attempt=r.attempt,
                    candidate=r.candidate,  # type: ignore[arg-type]
                    winning_candidate=r.winning_candidate,  # type: ignore[arg-type]
                    reason=r.reason,
                    duration_seconds=r.duration_seconds,
                    pr_url=pr.pr_url if pr else None,
                    pr_number=pr.pr_number if pr else None,
                    pr_status=pr.status if pr else None,
                    created_at=r.created_at,
                    updated_at=r.updated_at,
                )
            )
        return items


@router.get("/{run_id}", response_model=RunStatusResponse)
def get_run(run_id: str, request: Request) -> RunStatusResponse:
    """Return core run status (`status`, `attempt`, `candidate`) plus proposed metadata."""
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        run = session.execute(select(Run).where(Run.run_id == run_id)).scalar_one_or_none()
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        pr = _latest_pr_for_run(session, run.id)
        return RunStatusResponse(
            status=run.status,  # type: ignore[arg-type]
            attempt=run.attempt,
            candidate=run.candidate,  # type: ignore[arg-type]
            run_id=run.run_id,
            case_id=run.case_id,
            base_sha=run.base_sha,
            seed=run.seed,
            reason=run.reason,
            winning_candidate=run.winning_candidate,  # type: ignore[arg-type]
            duration_seconds=run.duration_seconds,
            pr_url=pr.pr_url if pr else None,
            pr_number=pr.pr_number if pr else None,
            pr_status=pr.status if pr else None,
            created_at=run.created_at,
            updated_at=run.updated_at,
        )


@router.post("/{run_id}/stub-artifacts", tags=["development"])
def stage_stub_artifacts_endpoint(run_id: str, request: Request) -> dict[str, Any]:
    """DEVELOPMENT STUB ONLY: Copy development benchmark artifacts into `runs/{run_id}/`."""
    settings = request.app.state.settings
    if not (settings.benchmark_mode and settings.enable_dev_stub_agent):
        raise HTTPException(status_code=403, detail="Development stub endpoint is disabled")

    session_factory = request.app.state.session_factory
    with session_factory() as session:
        run = session.execute(select(Run).where(Run.run_id == run_id)).scalar_one_or_none()
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")

    dev_bench_dir = Path(__file__).resolve().parent.parent.parent / "benchmark" / "development"
    copied = stage_dev_stub_artifacts(settings.runs_dir / run_id, dev_bench_dir)
    return {
        "run_id": run_id,
        "stub": True,
        "notice": "Development stub artifacts staged (NOT generated by an AI agent).",
        "files": list(copied.keys()),
    }
