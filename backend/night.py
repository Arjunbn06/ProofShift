"""Local overnight coordinator. Run from the ProofShift root."""
import argparse
import ast
import difflib
import fcntl
import hashlib
import json
import keyword
import os
from pathlib import Path
import subprocess
import sys
import time

from backend.atomic import publish
from backend.services.sandbox import SandboxRunConfig, run_pytest_in_sandbox


def discover(root, source, allowed):
    for file in sorted((root / source).rglob("*.py")):
        rel = file.relative_to(root).as_posix()
        if not any(rel.startswith(prefix.rstrip("/") + "/") for prefix in allowed):
            continue
        parts = file.relative_to(root / source).with_suffix("").parts
        if any(not x.isidentifier() or keyword.iskeyword(x) for x in parts):
            continue
        if file.stat().st_size > 12000 or file.name == "__init__.py":
            continue
        try:
            tree = ast.parse(file.read_text())
        except (SyntaxError, UnicodeError):
            continue
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef) or fn.name.startswith("_") or fn.decorator_list:
                continue
            doc = ast.get_docstring(fn)
            if doc:
                yield dict(file=str(file), root=str(root), relative=rel, module=".".join(parts),
                           fn=fn.name, source=source, requirements=f"{fn.name}({ast.unparse(fn.args)})\n{doc}")


def reproducer(job, example):
    if not isinstance(example, dict) or set(example) != {"args", "expected"} or not isinstance(example["args"], list):
        raise ValueError("Expected one positional return-value example")
    data = json.dumps(example, allow_nan=False)
    if len(data) > 4096:
        raise ValueError("Example too large")
    return (f"import json\nfrom {job['module']} import {job['fn']} as target\n\n"
            f"def test_documented_behavior():\n    case = json.loads({data!r})\n"
            "    assert target(*case['args']) == case['expected']\n")


def stage(action, folder, data):
    job = json.loads((folder / "job.json").read_text())
    if action == "probe":
        test = folder / "test_reproducer.py"
        publish(test, reproducer(job, data))
        result = run_pytest_in_sandbox(SandboxRunConfig(
            workspace_dir=Path(job["root"]), output_dir=folder / "probe",
            test_mount_path=test, pythonpath_subdir=job["source"], label="docstring",
            image=job["image"]))
        publish(folder / "probe.json", json.dumps(result.to_contract_outcome()))
        if result.status == "passed":
            return "matched"
        if result.failure_kind != "assertion" or result.failed != 1 or result.collected != 1:
            raise RuntimeError(f"Unconfirmed probe: {result.status}/{result.failure_kind}")
        return "confirmed"
    original = Path(job["file"]).read_text()
    data = data.rstrip() + "\n"
    before, after = ast.parse(original), ast.parse(data)
    def mask(tree):
        targets = [f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name == job["fn"]]
        if len(targets) != 1:
            raise ValueError("Missing or duplicate target")
        fn = targets[0]
        fn.body = fn.body[:1] if ast.get_docstring(fn) else []
        return ast.dump(tree)
    if mask(before) != mask(after) or ast.dump(ast.parse(original)) == ast.dump(ast.parse(data)):
        raise ValueError("Change must be confined to the documented function body")
    rel = job["relative"]
    diff = "".join(difflib.unified_diff(original.splitlines(True), data.splitlines(True), "a/"+rel, "b/"+rel))
    publish(folder / "A.diff", diff)
    return "ready"


def overnight(args):
    from fastapi.testclient import TestClient
    from backend.config import Settings
    from backend.main import create_app
    from backend.services.patch import create_snapshot_from_git_commit
    from backend.services.reporter import generate_morning_report

    settings = Settings(worker_enabled=False, execution_mode="docker", benchmark_mode=False,
                        enable_dev_stub_agent=False, use_git_archive=True)
    repo = args.repo.resolve()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    if Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=repo, text=True).strip()) != repo:
        raise ValueError("Supply the Git repository root")
    settings.target_repo_dir = repo
    settings.allowed_source_paths_csv = args.source.rstrip("/") + "/"
    settings.pythonpath_subdir = args.source
    if not all(p.isidentifier() for p in args.source.split("/")):
        raise ValueError("Supply a relative Python source directory")
    root = settings.runs_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock = (root / "night.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    batch = root / "night" / sha / str(args.seed)
    batch.mkdir(parents=True, exist_ok=True)
    snapshot = batch / "base"
    if not snapshot.exists():
        temp = batch / "snapshot.tmp"
        create_snapshot_from_git_commit(repo, sha, temp)
        temp.rename(snapshot)
    if not (snapshot / args.source).is_dir():
        raise ValueError("No such source directory at HEAD")
    deadline = time.monotonic() + args.hours * 3600
    app = create_app(settings)
    worker = app.state.worker
    rows = {}
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "DOCKER_HOST") if k in os.environ}
    start = time.time()
    with TestClient(app) as client:
        worker.recover_interrupted_runs()
        app.state.monitor.start()
        try:
            for job in discover(snapshot, args.source, settings.allowed_source_paths):
                if time.monotonic() >= deadline:
                    break
                case = hashlib.sha256((job["relative"]+"#"+job["fn"]).encode()).hexdigest()[:24]
                folder = batch / case
                folder.mkdir(exist_ok=True)
                job["image"] = settings.docker_image
                publish(folder / "job.json", json.dumps(job))
                row = rows[case] = {"target": job["relative"]+"#"+job["fn"]}
                try:
                    subprocess.run(["node_modules/.bin/tsx", "orchestration/live.ts", str(folder)],
                                   env=env, check=True, timeout=900)
                    state = json.loads((folder / "progress.json").read_text())
                    row.update(repair_provider=(state.get("build") or {}).get("provider"), tirion_failure=state.get("tirionFailure"))
                    if state.get("stop"):
                        row["status"] = state["stop"]
                        continue
                    res = client.post("/runs", json=dict(case_id=case, base_sha=sha, seed=args.seed))
                    res.raise_for_status()
                    rid = res.json()["run_id"]
                    dest = root / rid
                    if res.json()["status"] == "queued":
                        # A.diff is the readiness marker, always written last.
                        for name in ("test_reproducer.py", "A.diff"):
                            publish(dest / name, (folder / name).read_text())
                        worker.process_one(rid)
                    row.update(client.get("/runs/"+rid).json())
                    if (dest / "results.json").exists():
                        ev = json.loads((dest / "results.json").read_text())["candidates"]["A"]
                        row.update(sonar=ev["sonarqube"], gates=ev["gates"], evidence=str(dest / "results.json"))
                except Exception as exc:
                    row.update(status="parked", reason=type(exc).__name__, checkpoint=str(folder))
        finally:
            app.state.monitor.stop()
            events = []
            if settings.events_log_path.exists():
                for line in settings.events_log_path.read_text().splitlines():
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        continue
            runs = [r for r in rows.values() if "run_id" in r]
            report = generate_morning_report(runs=runs, events=[e for e in events if e.get("run_id") in {r["run_id"] for r in runs}],
                                             pull_requests=[r for r in runs if r.get("pr_url")])
            report["elapsed_seconds"] = round(time.time() - start, 2)
            report["evidence_references"] = [r["evidence"] for r in runs if r.get("evidence")]
            report.update(base_sha=sha, targets=list(rows.values()), actual_additional_cost_inr=None)
            publish(batch / "morning.json", json.dumps(report, indent=2))
            print(batch / "morning.json")
            lock.close()
    if any(row.get("status") == "parked" for row in rows.values()):
        raise SystemExit(2)


if __name__ == "__main__":
    if sys.argv[1:2] in (["probe"], ["patch"]):
        print(stage(sys.argv[1], Path(sys.argv[2]), json.load(sys.stdin)))
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("repo", type=Path)
        parser.add_argument("--source", default="src")
        parser.add_argument("--seed", type=int, default=0)
        parser.add_argument("--hours", type=float, default=6)
        overnight(parser.parse_args())
