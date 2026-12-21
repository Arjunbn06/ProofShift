"""Single-command ProofShift platform demonstration using the DEVELOPMENT STUB.

WARNING: This script uses the deterministic development fixture (`benchmark/development/`)
and NOT a real AI agent. When SonarQube is disabled/unavailable, SonarQube gates are
honestly reported as UNVERIFIED and are NOT treated as passing.

Usage:
    .\\.venv\\Scripts\\python.exe scripts/demo.py
    .\\.venv\\Scripts\\python.exe scripts/demo.py --mode docker
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from backend.config import Settings, get_settings
from backend.main import create_app
from backend.services.sandbox import check_docker_available


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ProofShift platform end-to-end demo (dev stub)")
    parser.add_argument(
        "--mode",
        choices=("docker", "trusted_host"),
        default="docker",
        help="Execution environment for the development fixture (default: docker)",
    )
    parser.add_argument("--seed", type=int, default=7, help="Deterministic seed")
    parser.add_argument(
        "--no-sonar",
        action="store_true",
        help="Force SONAR_ENABLED=false instead of reading .env",
    )
    args = parser.parse_args()

    mode = args.mode
    if mode == "docker":
        status = check_docker_available("proofshift-runner:latest")
        if not status.available or not status.image_present:
            print(f"[ProofShift Demo] Docker unavailable or image missing: {status.error}")
            print("[ProofShift Demo] Start Docker Desktop and build Dockerfile.runner, or pass --mode trusted_host.")
            return 1

    env_settings = get_settings()
    sonar_enabled = False if args.no_sonar else env_settings.sonar_enabled

    demo_dir = ROOT / "runs" / "demo"
    demo_dir.mkdir(parents=True, exist_ok=True)
    dev_bench = ROOT / "benchmark" / "development"

    settings = Settings(
        database_url=f"sqlite:///{(demo_dir / 'demo.db').resolve()}",
        runs_dir=demo_dir,
        events_log_path=demo_dir / "events.jsonl",
        target_repo_dir=dev_bench / "buggy",
        allowed_source_paths_csv="src/pricing/",
        regression_target="tests",
        pythonpath_subdir="src",
        dev_hidden_check_path=dev_bench / "hidden_checks" / "test_dev_hidden.py",
        expected_failure_reason="AssertionError",
        execution_mode=mode,
        benchmark_mode=True, enable_dev_stub_agent=True,
        worker_enabled=False,
        sonar_enabled=sonar_enabled,
        sonar_url=env_settings.sonar_url,
        sonar_token=env_settings.sonar_token,
        sonar_scanner_image=env_settings.sonar_scanner_image,
        sonar_project_prefix=env_settings.sonar_project_prefix,
        sonar_timeout_seconds=env_settings.sonar_timeout_seconds,
        github_publish_enabled=False,
    )

    print(
        f"[ProofShift Demo] Starting platform "
        f"(execution_mode={mode}, sonar_enabled={sonar_enabled}, sonar_url={settings.sonar_url}, "
        f"dev_stub=True, github=DRY_RUN)"
    )
    if not sonar_enabled:
        print("[ProofShift Demo] Note: SonarQube is disabled -> quality gate will honestly report UNVERIFIED.")

    app = create_app(settings)
    with TestClient(app) as client:
        resp = client.post(
            "/runs",
            json={"case_id": "DEV-PRICING-DEMO", "base_sha": "dead001", "seed": args.seed},
        )
        resp.raise_for_status()
        created = resp.json()
        run_id = created["run_id"]
        print(f"[ProofShift Demo] Created run: {run_id} (idempotent_replay={created.get('idempotent_replay')})")

        stub = client.post(f"/runs/{run_id}/stub-artifacts").json()
        print(f"[ProofShift Demo] Staged dev stub artifacts: {stub['files']}")

        print("[ProofShift Demo] Running verification pipeline...")
        app.state.worker.process_one()

        results = client.get(f"/runs/{run_id}/results").json()
        report = client.get("/reports/morning").json()

    print("\n=== Verification Summary ===")
    print(json.dumps(
        {
            "run_id": run_id,
            "status": results["status"],
            "terminal_reason": results.get("terminal_reason"),
            "judge_decision": results.get("judge_decision"),
            "candidates": {
                cid: {
                    "verification_status": ev["verification_status"],
                    "original_reproducer": ev["original_test_outcome"]["status"],
                    "patched_reproducer": ev["patched_test_outcome"]["status"],
                    "regression_count": ev["regression_count"],
                    "hidden_test": ev["hidden_test_outcome"]["status"],
                    "sonar_gate": ev["sonarqube_quality_gate_status"],
                    "changed_lines": ev["changed_lines"],
                    "duration_seconds": ev["execution_duration_seconds"],
                    "rejection_reason": ev["rejection_reason"],
                }
                for cid, ev in results["candidates"].items()
            },
            "morning_report_path": str(demo_dir / "morning_report.json"),
            "results_json_path": str(demo_dir / run_id / "results.json"),
            "actual_additional_cost_inr": report["actual_additional_cost_inr"],
        },
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
