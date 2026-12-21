"""ProofShift FastAPI backend application."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text

from backend.config import Settings, get_settings
from backend.database import create_db_engine, init_db
from backend.models import Run
from backend.routes import results, runs
from backend.schemas import HealthResponse
from backend.services.monitor import EventLogger, ResourceHeartbeatMonitor
from backend.services.sandbox import check_docker_available
from backend.services.sonar import SonarConfig, SonarService
from backend.worker import RunWorker

logger = logging.getLogger("proofshift.api")


def create_app(
    settings_override: Settings | None = None,
    *,
    sonar_service: SonarService | None = None,
) -> FastAPI:
    settings = settings_override or get_settings()
    settings.runs_dir.mkdir(parents=True, exist_ok=True)

    engine = create_db_engine(settings.database_url)
    session_factory = init_db(engine)
    event_logger = EventLogger(settings.events_log_path)
    worker = RunWorker(
        session_factory,
        settings,
        event_logger,
        sonar_service=sonar_service,
    )

    def _queue_depth() -> int:
        with session_factory() as s:
            return len(s.execute(select(Run.id).where(Run.status == "queued")).all())

    monitor = ResourceHeartbeatMonitor(
        event_logger,
        interval_seconds=settings.monitor_interval_seconds,
        queue_depth_fn=_queue_depth,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.worker_enabled:
            worker.start()
            monitor.start()
        try:
            yield
        finally:
            if settings.worker_enabled:
                worker.stop()
                monitor.stop()

    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        description="ProofShift autonomous verification, evaluation, and publishing platform.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.event_logger = event_logger
    app.state.worker = worker
    app.state.monitor = monitor
    app.state.sonar_service = sonar_service

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled API error: %s", exc)
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "error_type": type(exc).__name__},
        )

    app.include_router(runs.router)
    app.include_router(results.router)

    @app.get("/health", response_model=HealthResponse, tags=["health"])
    def health() -> HealthResponse:
        db_ok = "ok"
        try:
            with session_factory() as s:
                s.execute(text("SELECT 1"))
        except Exception as exc:
            db_ok = f"error: {exc}"

        docker_status = check_docker_available(settings.docker_image)
        sonar = sonar_service or SonarService(
            SonarConfig(
                enabled=settings.sonar_enabled,
                base_url=settings.sonar_url,
                token=settings.sonar_token,
            )
        )
        sonar_ok, sonar_msg = sonar.check_health()

        overall = "ok" if db_ok == "ok" else "degraded"
        return HealthResponse(
            status=overall,
            database=db_ok,
            docker_available=docker_status.available,
            docker_image_present=docker_status.image_present,
            docker_server_version=docker_status.server_version,
            execution_mode=settings.execution_mode,
            sonar_enabled=settings.sonar_enabled,
            sonar_status=("UP" if sonar_ok else f"UNVERIFIED ({sonar_msg})"),
            github_publish_enabled=settings.github_publish_enabled,
            worker_running=worker.is_running,
            details=settings.redacted_summary(),
        )

    return app


app = create_app()
