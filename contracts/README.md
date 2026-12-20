# ProofShift Shared Agent–Platform Contract

Version: `1.0.0`

This directory defines the stable, sponsor-independent interface between the **AI Agent side** (`agents/`, `memory/`, `orchestration/`) and the **Platform side** (`backend/`, `benchmark/`, `dashboard/`).

- Machine-readable run API schema: [run.json](run.json)
- Machine-readable results schema: [results.json](results.json)

## 1. Core HTTP Endpoints

### `POST /runs`

Creates a new verification run. The unique idempotency key is **`(case_id, base_sha, seed)`**. Repeated submissions with the same key return the existing `run_id`.

Request:

```json
{
  "case_id": "C04",
  "base_sha": "abc123",
  "seed": 7
}
```

Response:

```json
{
  "run_id": "R04",
  "status": "queued"
}
```

### `GET /runs/{run_id}`

Returns the current status of a run.

Core response:

```json
{
  "status": "testing",
  "attempt": 1,
  "candidate": "A"
}
```

## 2. Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    queued --> error
    running --> testing
    running --> error
    testing --> verified
    testing --> rejected
    testing --> error
    verified --> [*]
    rejected --> [*]
    error --> [*]
```

Every terminal state (`verified`, `rejected`, `error`) records an explicit reason.

## 3. Artifact Handoff Layout

The agent produces these files before verification executes:

```text
runs/{run_id}/
├── A.diff
├── B.diff
└── test_reproducer.py
```

The platform writes verification outputs without modifying agent inputs:

```text
runs/{run_id}/
├── results.json
└── logs/
    ├── candidate_A/
    └── candidate_B/
```

Security note: The platform treats `A.diff`, `B.diff`, and `test_reproducer.py` as untrusted inputs when executing candidate code. Agent-generated output is never trusted as verification metadata.

## 4. Required `results.json` Fields per Candidate

| Field | Type | Description |
| --- | --- | --- |
| `candidate_id` | `"A" \| "B"` | Candidate identifier |
| `original_test_outcome` | `TestOutcome` | Reproducer outcome on unmodified `base_sha` |
| `patched_test_outcome` | `TestOutcome` | Identical reproducer outcome after patch |
| `expected_failure_reason` | `string \| null` | Expected failure reason checked against original run |
| `regression_count` | `integer \| null` | New regression failures (`null` if suite did not complete) |
| `hidden_test_outcome` | `TestOutcome` | Hidden expected-behavior check outcome (no answer leakage) |
| `sonarqube_quality_gate_status` | `OK \| ERROR \| WARN \| UNVERIFIED \| NOT_RUN` | Only `OK` passes |
| `sonarqube_scan_id` | `string \| null` | Scan ID bound to this exact candidate revision |
| `new_high_severity_issues` | `integer \| null` | Newly introduced high-severity issues vs baseline |
| `changed_lines` | `integer` | Total added + removed lines in validated diff |
| `execution_duration_seconds` | `number` | Wall-clock verification time in seconds |
| `log_paths` | `LogPaths` | Paths to raw logs and saved diffs |
| `verification_status` | `verified \| rejected \| error` | Candidate verification status |
| `rejection_reason` | `string \| null` | Mandatory reason when not `verified` |

## 5. Mandatory Verification Gates

A candidate is `verified` **only if every single check passes** (missing checks never count as passing):

1. Original reproducer fails for the expected reason.
2. Identical reproducer passes after applying the candidate patch.
3. Hidden expected behavior is satisfied.
4. Zero new regression failures.
5. No unauthorized files are modified (explicit allowed source paths only).
6. Execution completes within configured timeouts and resource limits.
7. SonarQube quality gate status is `OK`.
8. Zero newly introduced high-severity SonarQube issues.

## 6. Judge Selection Rules

The Judge agent owns final selection over the platform's evidence:

1. Discard any candidate that fails any mandatory verification gate.
2. If both pass, select the candidate with **fewer `changed_lines`**.
3. If still tied, select the candidate with **lower `execution_duration_seconds`**.
4. If neither passes, **abstain** and create no pull request.

## 7. Proposed Additional Fields (Non-Breaking Extensions)

The core request/response fields above remain unchanged. The following optional fields are proposed for teammate review and coordination:

- On `POST /runs` response:
  - `idempotent_replay` (`boolean`): `true` when returning an existing run for a duplicate `(case_id, base_sha, seed)`.
- On `GET /runs/{run_id}` response:
  - `run_id`, `case_id`, `base_sha`, `seed`: echoed identifiers for dashboard/debugging convenience.
  - `reason`: mandatory terminal reason for `verified`, `rejected`, or `error`.
  - `winning_candidate`: `"A"`, `"B"`, or `null`.
  - `created_at`, `updated_at`: ISO-8601 UTC timestamps.
- Optional sidecar file `runs/{run_id}/metadata.json` (never required, never trusted for pass/fail):
  - `expected_failure_reason`: substring or exception name expected when `test_reproducer.py` runs on `base_sha`.
  - `allowed_paths`: informational hint only (platform still enforces its own allowlist).
  - `agent_notes`: free-text diagnostic context.
- On `results.json`:
  - `terminal_reason`, `generated_at`, `judge_decision`.
  - Per candidate: `regression_test_outcome`, `sonarqube` (detailed object), `modified_files`, `gates` (boolean breakdown), `patch_sha256` (digest checked before PR publication).

## 8. Integration Requirements for Teammate

1. Before polling `GET /runs/{run_id}` for verification results, write `A.diff`, `B.diff`, and `test_reproducer.py` into `runs/{run_id}/` (or use a future internal upload endpoint agreed upon separately).
2. Keep diffs in standard unified Git diff format relative to the repository root (`a/src/...`, `b/src/...`).
3. Ensure `test_reproducer.py` fails on the buggy `base_sha` via an assertion/expected error and collects at least 1 test (zero collected tests are rejected).
4. Never read or write credentials, hidden benchmark answers, or SonarQube tokens from agent code.
5. Never reference sponsor-specific APIs inside the shared contract schemas.
