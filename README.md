# ProofShift

ProofShift scans documented Python functions at a Git commit, generates executable examples with local Qwen, and tests each example in Docker. When an assertion fails, Omega invokes Tirion and falls back to direct local Ollama if the Tirion build fails. The report records the provider and any Tirion error. The worker checks a single patch against the original failure and the repository’s regression suite.

## Run locally

Use a Mac or Linux machine with Git, Node, Python, Docker, Ollama and Tirion on PATH. From the ProofShift checkout, prepare the dependencies and runner.

```sh
npm ci
npm ci --prefix orchestration
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
docker build -t proofshift-runner:latest -f Dockerfile.runner .
ollama pull qwen2.5-coder:3b
npm run tirion:smoke
```

Start a scan with a six-hour scheduling budget.

```sh
npm run night -- /absolute/path/to/python-repository --source src --hours 6
```

Use a repository whose committed tests run with pytest in the runner image. Include target-specific dependencies in that image when needed. The scanner reads documented top-level functions under the supplied source directory. The run ends when it exhausts eligible functions. An in-flight function can finish after the scheduling deadline. Repeating the command with the same commit and seed resumes saved stages.

## Evidence

The overnight coordinator uses the same FastAPI routes and SQLite worker as the dashboard. Each run publishes its reproducer before A.diff. The worker compares original and patched pytest results, enforces the file allowlist and checks regressions. Benchmark mode additionally runs its hidden checks. Inspect runs/night/<commit>/<seed>/morning.json for target outcomes, and each run’s results.json for individual gates.

SonarQube Cloud is optional to configure and mandatory for a Cloud-verified result. To use an existing account, configure SONAR_ENABLED, SONAR_URL, SONAR_ORGANIZATION, SONAR_BASE_KEY, SONAR_CANDIDATE_KEY and SONAR_TOKEN privately. Use two distinct dedicated projects with CLI scanning enabled and one verifier writing them at a time. An unavailable scan leaves the quality gate unverified. GitHub publishing defaults to dry run. The default local workflow requires no model API key.

## Verification and attribution

```sh
npm test
node_modules/.bin/tsc -p orchestration
.venv/bin/python -m pytest tests
npm ci --prefix dashboard
npm run build --prefix dashboard
```

Codex assisted with implementation. Credit Tirion for a repair only when its recorded session reports a successful tool action and the expected file changed. The development pricing fixture and controlled Omega benchmark are test fixtures. Their outcomes do not measure model repair accuracy or establish hackathon eligibility.

### Repair and coverage checks

Run `npm run coverage` with Docker running to generate both coverage reports. The scanner reads `coverage/python.xml` and `coverage/lcov.info` and waits for the configured quality gate. Keep the main SonarCloud project separate from the two disposable comparison projects.

Run `npm run repair:verify` for a synthetic arithmetic repair using Omega, Tirion's free model, Docker and SonarCloud. Configure the token, organization and two dedicated project keys privately. Exit code 2 means the comparison did not verify the repair. A successful Docker run alone cannot verify it. Rebuild the runner after changing Dockerfile.runner. Set `PROOFSHIFT_LOCAL_ONLY=1` for local-only repairs in `npm run night`.

The property audit is separate from autonomous repairs. For seeds logged at revision 43d093f, replay with that revision. Later versions enumerate all 432 combinations of depth and invalid prefixes in each cycle. Seed and index determine the names and starting position. No security decisions depend on unpredictable test inputs.

### Unattended regression test review

Run `npm run audit:tests` from a clean checkout with the rebuilt Docker runner
and local Ollama model available. Omega runs an unchanged baseline for each
service and then runs the same suite against isolated, single-change copies.
It asks the local model for a focused test suggestion when a mutation survives.
An infrastructure failure is inconclusive. A missing review is recorded separately.
No proposed change is applied to the repository.

The default budget is six hours. Set `PROOFSHIFT_AUDIT_SECONDS` to shorten it.
The last case can finish after the deadline. Execution stops when the queue is
empty. Restart on the same commit to skip completed cases and retry interrupted
work. Inspect `logs/audit-<commit>/events.jsonl` and individual JSON checkpoints
for observed durations and outcomes. Test reviews do not count as verified
repairs. The repair workflow still requires independent Docker and Sonar gates.
