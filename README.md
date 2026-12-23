# ProofShift

**Overnight bug finding and repair for documented Python functions, where every fix has to prove itself.**

ProofShift reads the docstrings in a repository, uses a local LLM to find behaviour that contradicts them, reproduces each failure in a Docker sandbox, attempts a fix and checks that fix against independent gates. No patch is applied to your repository automatically.

## How it works

```mermaid
flowchart LR
    A[Scout] --> B[Red Team]
    B --> C[Docker evidence]
    C -->|assertion fails| D[Repair]
    D --> E[Verification worker]
    E --> F[Report]
```

1. **Scout** reads a documented top-level function and flags a suspected bug.
2. **Red Team** builds a concrete example of the documented behaviour.
3. **Docker evidence** runs that example. Only a real assertion failure moves on.
4. **Repair** asks Tirion for a fix, with up to three attempts. If Tirion builds fail, the last attempt uses local Ollama. A rate-limit or authentication error parks the job.
5. **Verification** checks the patch in a fresh sandbox against the reproducer, the regression suite and the file allowlist.
6. **Report** records outcomes, the repair provider and any errors.

A run is marked `verified` only if every required gate passes, including a SonarQube quality gate. A missing check never counts as a pass.

## Tech stack

| Layer | Tools |
| --- | --- |
| Agents and orchestration | TypeScript, Omega Core |
| Models | Ollama (`qwen2.5-coder:3b`), Tirion |
| Backend | Python, FastAPI, SQLAlchemy, SQLite |
| Sandbox | Docker, pytest |
| Dashboard | React, Vite, Tailwind CSS, Recharts |
| Testing and quality | Vitest, pytest, coverage.py, SonarQube |

## Getting started

### Prerequisites

macOS or Linux with Git, Node.js, Python, Docker, [Ollama](https://ollama.com) and Tirion on your `PATH`.

### Install

```sh
git clone https://github.com/arjunbn06/proofshift.git
cd proofshift

npm ci
npm ci --prefix orchestration
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

docker build -t proofshift-runner:latest -f Dockerfile.runner .
ollama pull qwen2.5-coder:3b
```

### Choose a repair mode

```sh
# Local only: no model API key needed
export PROOFSHIFT_LOCAL_ONLY=1

# Or use Tirion through OpenRouter
export OPENROUTER_API_KEY=your-key
npm run tirion:smoke
```

### Run a scan

```sh
npm run night -- /absolute/path/to/python-repo --source src --hours 6
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--source` | `src` | Source directory to scan, relative to the repository root |
| `--hours` | `6` | Scheduling budget. A function already in progress may finish late |
| `--seed` | `0` | Run identifier. The same commit and seed resume saved stages |

The target must be a Git repository root whose committed tests run with pytest inside the runner image. Add any extra dependencies to `Dockerfile.runner` and rebuild.

Results are written to `runs/night/<commit>/<seed>/morning.json`, with per-gate evidence in each run's `results.json`. The command exits with code `2` if any job was parked.

## Dashboard and API

```sh
# Terminal 1: API on port 8000
.venv/bin/uvicorn backend.main:app --port 8000

# Terminal 2: dashboard on http://localhost:5173
npm ci --prefix dashboard
npm run dev --prefix dashboard
```

| Endpoint | Purpose |
| --- | --- |
| `GET /health` | Status of the database, Docker, SonarQube and worker |
| `POST /runs` | Create a verification run |
| `GET /runs`, `GET /runs/{id}` | List runs or get one |
| `GET /runs/{id}/results` | Verification evidence |
| `GET /runs/{id}/logs` | Events, diffs and log excerpts |
| `GET /metrics/summary` | Aggregate metrics |
| `GET /reports/morning` | Morning report |

## Configuration

Copy `.env.example` to `.env` for backend settings. Export model API keys and `PROOFSHIFT_*` variables in your shell.

- **SonarQube** is optional to set up, but runs cannot be `verified` without it. For SonarCloud, set the `SONAR_*` variables and use two separate, dedicated comparison projects.
- **GitHub publishing** is a dry run unless you set `GITHUB_PUBLISH_ENABLED=true`.

## Testing

```sh
npm test
node_modules/.bin/tsc -p orchestration
.venv/bin/python -m pytest tests
npm run build --prefix dashboard
```

| Command | What it does |
| --- | --- |
| `npm run coverage` | Python and TypeScript coverage reports (Docker required) |
| `npm run omega:smoke` | Synthetic arithmetic repair |
| `npm run repair:verify` | The same repair with SonarCloud verification |
| `npm run audit:tests` | Mutation-style review of the test suite. Suggestions are never applied |

## Project structure

```text
agents/         Scout and Red Team agents
orchestration/  Pipeline, repair loop and audit
integrations/   Ollama and Tirion clients
backend/        FastAPI app, worker and verification services
contracts/      Shared agent and platform schemas
verification/   Evidence gate
dashboard/      React dashboard
benchmark/      Development fixtures
tests/          Vitest and pytest suites
```

## Limitations

- Only documented, public, undecorated top-level functions are scanned, in files up to 12,000 bytes (excluding `__init__.py`).
- Docker isolation shares the host kernel, so it is not a complete security boundary for hostile code.
- The bundled fixtures test the pipeline. They do not measure model repair accuracy.



## License

[MIT](LICENSE)
