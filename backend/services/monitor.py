"""Append-only JSONL event logging and periodic system resource monitoring.

Every event written to `events.jsonl` is redacted against common secret patterns
so tokens or hidden benchmark answers are never leaked into logs or reports.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil

_SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{12,}"),
    re.compile(r"squ_[A-Za-z0-9_]{12,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{12,}", re.IGNORECASE),
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_secrets(value: Any) -> Any:
    """Recursively redact token-like strings before writing logs."""
    if isinstance(value, str):
        out = value
        for pat in _SECRET_PATTERNS:
            out = pat.sub("[REDACTED]", out)
        return out
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for k, v in value.items():
            if any(tok in str(k).lower() for tok in ("token", "secret", "password", "authorization")):
                redacted[k] = "[REDACTED]"
            else:
                redacted[k] = redact_secrets(v)
        return redacted
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    return value


def sample_gpu_memory_mb() -> dict[str, float] | None:
    """Return GPU memory usage via nvidia-smi if available; otherwise None."""
    if shutil.which("nvidia-smi") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        first_line = proc.stdout.strip().splitlines()[0]
        used_str, total_str = [p.strip() for p in first_line.split(",", 1)]
        return {"used_mb": float(used_str), "total_mb": float(total_str)}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def sample_resources() -> dict[str, Any]:
    """Sample current host CPU, RAM, and optional GPU memory using psutil."""
    vm = psutil.virtual_memory()
    cpu_percent = psutil.cpu_percent(interval=0.0)
    sample: dict[str, Any] = {
        "cpu_percent": round(float(cpu_percent), 2),
        "ram_used_mb": round(vm.used / (1024 * 1024), 2),
        "ram_total_mb": round(vm.total / (1024 * 1024), 2),
        "ram_percent": round(float(vm.percent), 2),
        "gpu_memory": sample_gpu_memory_mb(),
    }
    return sample


class EventLogger:
    """Thread-safe, append-only JSONL structured event logger."""

    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        # Prime psutil cpu_percent counter so subsequent non-blocking calls are meaningful.
        psutil.cpu_percent(interval=None)

    def log_event(
        self,
        *,
        stage: str,
        outcome: str,
        run_id: str | None = None,
        case_id: str | None = None,
        attempt: int | None = None,
        candidate: str | None = None,
        duration_seconds: float | None = None,
        error: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "timestamp": utc_now_iso(),
            "run_id": run_id,
            "case_id": case_id,
            "stage": stage,
            "attempt": attempt,
            "candidate": candidate,
            "outcome": outcome,
            "duration_seconds": round(duration_seconds, 4) if duration_seconds is not None else None,
            "error": error,
        }
        if details:
            event["details"] = details
        safe_event = redact_secrets(event)

        line = json.dumps(safe_event, ensure_ascii=False)
        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return safe_event

    def read_events(
        self,
        *,
        run_id: str | None = None,
        stage: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        events: list[dict[str, Any]] = []
        with self._lock:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if run_id is not None and item.get("run_id") != run_id:
                continue
            if stage is not None and item.get("stage") != stage:
                continue
            events.append(item)
        return events[-limit:] if limit > 0 else events


class ResourceHeartbeatMonitor:
    """Background thread emitting heartbeat and psutil resource samples every interval."""

    def __init__(
        self,
        event_logger: EventLogger,
        *,
        interval_seconds: float = 60.0,
        queue_depth_fn: Any = None,
    ) -> None:
        self.event_logger = event_logger
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.queue_depth_fn = queue_depth_fn
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.started_at: float | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.started_at = time.monotonic()
        self._thread = threading.Thread(target=self._run_loop, name="proofshift-monitor", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def emit_once(self) -> dict[str, Any]:
        resources = sample_resources()
        if self.queue_depth_fn is not None:
            try:
                resources["queue_depth"] = int(self.queue_depth_fn())
            except Exception:
                resources["queue_depth"] = None
        return self.event_logger.log_event(
            stage="heartbeat",
            outcome="ok",
            details=resources,
        )

    def _run_loop(self) -> None:
        self.emit_once()
        while not self._stop_event.wait(self.interval_seconds):
            self.emit_once()
