# ProofShift local workflow

Run from the repository root with Docker Desktop and Ollama running. This checkout already has the dependencies. On another machine use npm ci, npm ci --prefix orchestration, ollama pull qwen2.5-coder:3b and docker pull python@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc.

    node_modules/.bin/tsx orchestration/cli.ts ollama
    node_modules/.bin/tsx orchestration/benchmark.ts
    node_modules/.bin/tsc -p orchestration
    node_modules/.bin/vitest run

The CLI accepts ollama or tirion followed by an optional job JSON path. Copy checkout.json for a different single-file Python function. Provide positional JSON arguments and one expected value or supported exception per case. Use trusted local job files. The reference and held-out cases stay out of model prompts. The demo cases are public. Hidden means withheld from the agents.

For platform integration call pipeline(job, mode, root) in workflow.ts with a private log directory. Use one worker per input and root. The CLI returns 0 for acceptance, 1 for rejection and 2 for a workflow error. Omega Core routes stage events. ProofShift writes atomic state.json checkpoints and events.jsonl under logs/proofshift keyed by input and mode. Repeat the command after interruption. A finished run returns its saved decision. Use a fresh root for independent trials or after workflow changes. An interrupted stage may execute again.

Read task, evidence, repair and verification using contracts/types.ts. No suspicion leaves task absent. patchPath contains a complete candidate replacement. Never auto-apply it. The original stays untouched. qualityGatePassed records a local Python AST policy and evidence rerun only. The policy targets simple functions without imports. Docker isolates code from the host. Tests and subject share a Python process, so this is not a tamper-proof judge for adversarial submissions. Treat logs and checkpoints as private trusted data.

Ollama is the direct fallback. The tirion option attempts Build for repair only, requires successful tool activity and a real candidate.py, and fails closed. No automatic substitution. The benchmark uses controlled fixtures including a known-good candidate, not model accuracy measurements.
