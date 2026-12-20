# ProofShift — Autonomous Python Bug Detection & Repair Platform

ProofShift is a local, ₹0-budget autonomous Python bug detection, repair, verification, evaluation, and publishing system built for Windows 11 with Docker Desktop and WSL2.

- **Agent side** (Arjun's ownership: `agents/`, `memory/`, `orchestration/`): Red Agent (detection & reproducer), Blue Agent (two candidate patches), Judge Agent (final selection), Ollama local LLM, Omega orchestration, Tirion integration, and agent memory.
- **Platform side** (`backend/`, `benchmark/`, `contracts/`, `dashboard/`, `tests/`, `scripts/`): Disposable Docker sandbox, patch validation, Pytest execution, SonarQube Community Build analysis, verification gates, persistent SQLite job queue, idempotent GitHub draft PR automation, monitoring/morning reporting, benchmark evaluator, and React dashboard.

> **Branch policy**: Platform development lives exclusively on `room/platform`. Teammate-owned directories (`agents/`, `memory/`, `orchestration/`) are untouched.

## Architecture

```mermaid
flowchart LR
    Agent["AI Agents (Teammate)<br/>Red / Blue / Judge"] -->|"POST /runs<br/>runs/{run_id}/A.diff, B.diff, test_reproducer.py"| API["FastAPI Backend<br/>backend/main.py"]
    API --> DB[("SQLite + WAL<br/>runs, candidates,<br/>test_results, events, prs")]
    API --> Worker["Persistent Worker<br/>backend/worker.py"]
    Worker --> Patch["Patch Validator<br/>git apply --check + allowlist"]
    Patch --> Sandbox["Disposable Docker Sandbox<br/>no network, non-root, ro-fs"]
    Sandbox --> Pytest["Pytest Runner<br/>JUnit XML + bounded logs"]
    Patch --> Sonar["SonarQube Community Build<br/>baseline vs candidate"]
    Worker --> Results["runs/{run_id}/results.json"]
    Worker --> GH["GitHub Draft PR Publisher<br/>(DRY-RUN by default)"]
    Worker --> Monitor["events.jsonl + psutil Heartbeat"]
    API --> Dash["React + Vite + Tailwind + Recharts<br/>dashboard/"]
```

## Repository Structure

```text
ProofShift/
├── agents/                         # Teammate-owned (untouched)
├── memory/                         # Teammate-owned (untouched)
├── orchestration/                  # Teammate-owned (untouched)
├── backend/
│   ├── main.py                     # FastAPI app + lifespan worker + /health
│   ├── config.py                   # pydantic-settings configuration
│   ├── database.py                 # SQLite + SQLAlchemy 2.0 (WAL mode)
│   ├── models.py                   # ORM tables (runs, candidates, test_results, events, pull_requests)
│   ├── schemas.py                  # Pydantic API schemas
│   ├── worker.py                   # Restart-safe persistent worker & CLI
│   ├── routes/
│   │   ├── runs.py                 # POST /runs, GET /runs, GET /runs/{run_id}, stub endpoint
│   │   └── results.py              # /results, /logs, /metrics/*, /reports/morning
│   └── services/
│       ├── runner.py               # Automated Pytest runner + JUnit XML parser
│       ├── sandbox.py              # Hardened disposable Docker sandbox
│       ├── patch.py                # Allowlist Git diff validator & snapshot applier
│       ├── verifier.py             # 8-gate verification pipeline + Judge helper + dev stub
│       ├── sonar.py                # SonarQube Community Build client & baseline diff
│       ├── github.py               # Idempotent draft PR publisher (dry-run default)
│       ├── monitor.py              # Append-only events.jsonl + psutil/GPU heartbeat
│       ├── reporter.py             # Morning report generator
│       └── evaluator.py            # 10-bug / 10-control benchmark evaluator
├── benchmark/development/          # Development-only pricing fixture (excluded from final benchmark)
├── contracts/
│   ├── run.json                    # Draft 2020-12 JSON Schema for run API
│   ├── results.json                # Draft 2020-12 JSON Schema for results.json
│   └── README.md                   # Shared integration contract & proposed extensions
├── dashboard/                      # React + Vite + Tailwind + Recharts dashboard
├── scripts/demo.py                 # Single-command end-to-end platform demo (dev stub)
├── tests/                          # Unit, mocked, recovery, and live Docker integration tests
├── Dockerfile.runner               # Minimal unprivileged Python 3.13 + pytest runner image
├── docker-compose.yml              # Local SonarQube Community Build + Postgres
├── pytest.ini                      # Pytest markers (`docker_integration`)
├── requirements.txt                # Pinned Python dependencies
├── .env.example                    # Safe environment variable template
└── .gitignore
```

## Windows 11 + WSL2 Setup

### 1. Prerequisites
- Python 3.13 (already configured in `.venv/`)
- Git for Windows
- Docker Desktop with WSL2 backend enabled and running
- Node.js 22+ and npm

### 2. Install Python dependencies
```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. Build the disposable Docker runner image
```powershell
docker build -f Dockerfile.runner -t proofshift-runner:latest .
```

### 4. Configure environment variables
```powershell
Copy-Item .env.example .env
```
By default:
- `EXECUTION_MODE=docker` (untrusted code executes inside `proofshift-runner:latest`).
- `SONAR_ENABLED=false` (SonarQube gates honestly report `UNVERIFIED` until enabled).
- `GITHUB_PUBLISH_ENABLED=false` (draft PR creation stays in dry-run mode until explicitly enabled).

### 5. (Optional) Start local SonarQube Community Build
```powershell
docker compose up -d
```
Wait until `http://localhost:9000` is UP, create a local user token in the SonarQube UI, then set in `.env`:
```env
SONAR_ENABLED=true
SONAR_URL=http://localhost:9000
SONAR_TOKEN=<your_local_sonar_token>
```
> Free Community Build lacks paid branch analysis, so `backend/services/sonar.py` scans each baseline and candidate under a unique project key (`proofshift-{run_id}-base` vs `proofshift-{run_id}-cand-{A|B}-{hash}`) and diffs high-severity issue fingerprints directly.

### 6. Start the FastAPI backend
```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```
OpenAPI docs: `http://127.0.0.1:8000/docs`

### 7. Start the React dashboard
```powershell
Set-Location dashboard
npm install
npm run dev
```
Open `http://localhost:5173` (polls backend via Vite `/api` proxy every 3 seconds).

## Single-Command Demonstration

Runs the full platform end-to-end against the development fixture (`benchmark/development/`) using the clearly labeled **development stub** (not a real AI agent):

```powershell
.\.venv\Scripts\python.exe scripts/demo.py --mode docker
```

## Development Benchmark

`benchmark/development/` contains `dev-pricing-001`, a pure-Python pricing module with an intentional tax-before-discount bug (`180.0 != 176.0`), matched `correct/` control, 7 regression tests, a reproducer, a dev-only hidden check, a valid candidate patch (`valid_candidate.diff`), and a regression-inducing candidate patch (`regression_candidate.diff`). It is strictly flagged `development_only: true` and `exclude_from_final_benchmark: true`.

## Agent–Platform Integration Contract (For Arjun)

See [contracts/README.md](contracts/README.md), [contracts/run.json](contracts/run.json), and [contracts/results.json](contracts/results.json).

Summary:
1. Call `POST /runs` with `{"case_id": "C04", "base_sha": "abc123", "seed": 7}` → returns `{"run_id": "R01", "status": "queued"}` (idempotent by `(case_id, base_sha, seed)`).
2. Write the agent artifacts into `runs/{run_id}/`:
   - `A.diff` (unified diff relative to repo root)
   - `B.diff` (unified diff relative to repo root)
   - `test_reproducer.py` (must collect ≥ 1 test and fail on `base_sha` via assertion)
3. Poll `GET /runs/{run_id}` until `status` is terminal (`verified`, `rejected`, or `error`).
4. Read `GET /runs/{run_id}/results` (or `runs/{run_id}/results.json`) for comparable evidence across Candidates A and B, all 8 mandatory verification gates, and Judge tie-breaking details.

## Running Tests

Run unit & mocked tests (no Docker daemon required):
```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v -m "not docker_integration"
```

Run live Docker integration tests (requires Docker Desktop and `proofshift-runner:latest`):
```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v -m docker_integration
```

Note: On Windows in this repo, invoke pytest via `.\.venv\Scripts\python.exe -m pytest`.

## GitHub Publishing Configuration (Disabled by Default)

To enable real draft PR creation (never auto-merged):
```env
GITHUB_PUBLISH_ENABLED=true
GITHUB_TOKEN=<fine_grained_pat_contents_write_and_pull_requests_write>
GITHUB_REPO=<owner>/<repo>
GITHUB_BASE_BRANCH=main
```
- Uses deterministic branches: `proofshift/fix-{case_id}-{run_id}-{candidate}`.
- Checks for an existing PR before creating one (crash-recovery deduplication).
- Verifies `patch_sha256` matches the exact verified patch prior to publishing.

## Overnight Unattended Execution & Replay

Run the standalone persistent worker with heartbeat & psutil resource sampling:
```powershell
.\.venv\Scripts\python.exe -m backend.worker --max-hours 6
```
Process queued runs once and exit:
```powershell
.\.venv\Scripts\python.exe -m backend.worker --once
```
Retrieve the live morning report:
```powershell
curl http://127.0.0.1:8000/reports/morning
```

## Evidence Replay

Each run persists immutable artifacts under `runs/{run_id}/`:
- `A.diff`, `B.diff`, `test_reproducer.py`
- `results.json`
- `logs/baseline/*`, `logs/candidate_A/*`, `logs/candidate_B/*`

Re-inspect via API: `GET /runs/{run_id}/results` and `GET /runs/{run_id}/logs`.

## Security Limitations

- **Docker is not absolute security**: containers share the Linux kernel inside WSL2's VM on Windows 11. Kernel exploits or noisy-neighbor CPU/I/O contention cannot be completely eliminated without microVMs (e.g., Firecracker/Kata).
- Sandbox runs enforce `--network none`, `--read-only`, `--cap-drop ALL`, `no-new-privileges`, non-root `10001:10001`, CPU/memory/PID limits, `noexec/nosuid` `/tmp`, no Docker socket, and no host credentials.
- Hidden benchmark answers must remain strictly outside the shared repository and agent-accessible APIs/logs.

## Known Issues & Unverified External Integrations

- **Live SonarQube scan**: `docker-compose.yml` and `backend/services/sonar.py` are implemented and verified with mocked `httpx` tests; a live SonarQube Community Build container scan has not yet been executed in this session.
- **Live GitHub draft PR push**: Implemented and verified in dry-run and mocked crash-deduplication tests; live push/PR creation is intentionally disabled until credentials and explicit approval are provided.
- **Live OOM kill (exit 137)** & **host OS symlink creation**: Verified via mocked unit tests.
- **`pytest.exe` trampoline**: Use `.\.venv\Scripts\python.exe -m pytest` on this Windows environment.
- **Teammate agent integration**: Waiting on Arjun's real Red/Blue/Judge agents on `feature/agents`; the platform currently ships with a clearly labeled deterministic development stub for testing.
