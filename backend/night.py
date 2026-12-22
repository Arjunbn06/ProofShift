"""Local overnight coordinator. Run from the ProofShift root."""
import argparse
import ast
import difflib
import fcntl
import hashlib
import json
import keyword
import re
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
from backend.evidence import valid_example as accepts_example, pricing_example
import sys
import time
import threading

from backend.atomic import contained, publish
from backend.config import Settings
from backend.services.sandbox import SandboxRunConfig, run_pytest_in_sandbox


def discover(root, source, allowed):
    for file in sorted(contained(root, source).rglob("*.py")):
        if file.is_symlink() or not file.is_file():
            continue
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


def load_case(root, key):
    if not re.fullmatch(r"night/(?:[a-f0-9]{40}|[a-f0-9]{64})/-?[0-9]+/[a-f0-9]{24}", key):
        raise ValueError("Invalid case identifier")
    folder = contained(root, key)
    snapshot = contained(root, key.rsplit("/", 1)[0] + "/base")
    record = json.loads(contained(folder, "job.json").read_text())
    source = record["source"]
    if not all(part.isidentifier() for part in source.split("/")):
        raise ValueError("Invalid source")
    relative = record["relative"]
    file = contained(snapshot, relative)
    case = hashlib.sha256((relative + "#" + record["fn"]).encode()).hexdigest()[:24]
    if (case != folder.name or not file.is_relative_to(snapshot / source)
            or str(file) != record["file"] or str(snapshot) != record["root"]):
        raise ValueError("Job does not match snapshot")
    for job in discover(snapshot, source, [source + "/"]):
        if job["file"] == str(file) and job["fn"] == record["fn"]:
            return folder, job, file.read_text()
    raise ValueError("Unknown target")


def stage(action, key, data):
    settings = Settings()
    root = settings.runs_dir.absolute()
    folder, job, original = load_case(root, key)
    progress = contained(folder, "progress.json")
    if action == "load":
        state = json.loads(progress.read_text()) if progress.exists() else {"next": 0}
        return json.dumps(dict(job=job, original=original, state=state))
    if action == "save":
        publish(progress, json.dumps(data), root=root)
        return "saved"
    if action == "reference":
        return json.dumps(pricing_example(job, data))
    if action == "test":
        return json.dumps(contained(folder, "test_reproducer.py").read_text())
    if action not in ("probe", "patch", "check"):
        raise ValueError("Invalid action")
    if action == "probe":
        if isinstance(data, dict) and data.get("unsupported") is True:
            return "No deterministic example"
        if isinstance(data, dict) and job["module"] == "pricing.calculator":
            reference = pricing_example(job, data.get("args"))
            if reference is None:
                return "Invalid model example"
            data = reference
        test = folder / "test_reproducer.py"
        try:
            script = reproducer(job, data)
        except ValueError:
            return "Invalid model example"
        if not accepts_example(job, original, data):
            return "Unsupported positional example"
        publish(test, script, root=root)
        result = run_pytest_in_sandbox(SandboxRunConfig(
            workspace_dir=Path(job["root"]), output_dir=contained(folder, "probe"),
            test_mount_path=test, pythonpath_subdir=job["source"], label="docstring",
            image=settings.docker_image))
        publish(folder / "probe.json", json.dumps(result.to_contract_outcome()), root=root)
        if result.status == "passed":
            return "matched"
        if result.failure_kind != "assertion" or result.failed != 1 or result.collected != 1:
            return f"Unconfirmed probe: {result.status}/{result.failure_kind}"
        return "confirmed"
    if action == "check":
        return check_candidate(folder, job, data, settings)
    data = data.rstrip() + "\n"
    validate_change(job, original, data)
    rel = job["relative"]
    diff = "".join(difflib.unified_diff(original.splitlines(True), data.splitlines(True), "a/"+rel, "b/"+rel))
    publish(folder / "A.diff", diff, root=root)
    return "ready"


def validate_change(job, original, data):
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


def check_candidate(folder, job, source, settings):
    """Use a disposable copy and the immutable reproducer before worker submission."""
    from backend.services.sandbox import validate_no_unsafe_symlinks
    root = Path(job["root"])
    if not isinstance(source, str) or not source.strip() or len(source) > 16000:
        return "Missing or oversized source"
    try:
        validate_change(job, contained(root, job["relative"]).read_text(), source)
    except (SyntaxError, ValueError):
        return "Invalid syntax, unchanged code or edit outside target function"
    validate_no_unsafe_symlinks(root, reject_symlinks=True)
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp) / "workspace"
        shutil.copytree(root, workspace, symlinks=True)
        publish(workspace / job["relative"], source, root=workspace)
        result = run_pytest_in_sandbox(SandboxRunConfig(
            workspace_dir=workspace, output_dir=Path(tmp)/"out",
            test_mount_path=contained(folder, "test_reproducer.py"),
            pythonpath_subdir=job["source"], image=settings.docker_image, label="corrective"))
        if result.status == "passed" and result.collected == result.passed == 1:
            return "passed"
        return "Reproducer failed: " + str(result.failure_kind)


def overnight(args):
    from fastapi.testclient import TestClient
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
    root = settings.runs_dir.absolute()
    if root.is_symlink():
        raise ValueError("Linked runs directory")
    root.mkdir(parents=True, exist_ok=True)
    lock = contained(root, "night.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    batch = contained(root, f"night/{sha}/{args.seed}")
    batch.mkdir(parents=True, exist_ok=True)
    snapshot = contained(batch, "base")
    if not snapshot.exists():
        temp = contained(batch, "snapshot.tmp")
        create_snapshot_from_git_commit(repo, sha, temp)
        temp.rename(snapshot)
    if not contained(snapshot, args.source).is_dir():
        raise ValueError("No such source directory at HEAD")
    deadline = time.monotonic() + args.hours * 3600
    app = create_app(settings)
    worker = app.state.worker
    rows = {}
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "DOCKER_HOST", "PROOFSHIFT_PROVIDER", "PROOFSHIFT_REQUIRE_TIRION", "OPENROUTER_API_KEY") if k in os.environ}
    if os.environ.get("PROOFSHIFT_LOCAL_ONLY") == "1":
        env["PROOFSHIFT_LOCAL_ONLY"] = "1"
    env["RUNS_DIR"] = str(root)
    env["DOCKER_IMAGE"] = settings.docker_image
    start = time.monotonic()
    logger = app.state.event_logger
    batch_id = f"{sha}/{args.seed}"
    def record():
        publish(batch / "status.json", json.dumps(dict(batch=batch_id, targets=list(rows.values()),
                elapsed_seconds=round(time.monotonic()-start, 2), updated=time.time())),root=root)
    logger.log_event(stage="batch_started",outcome="running",case_id=batch_id)
    record()
    stop_updates = threading.Event()
    def refresh():
        while not stop_updates.wait(10):
            record()
    ticker = threading.Thread(target=refresh, daemon=True)
    with TestClient(app) as client:
        worker.recover_interrupted_runs()
        app.state.monitor.start()
        ticker.start()
        try:
            for job in discover(snapshot, args.source, settings.allowed_source_paths):
                if time.monotonic() >= deadline:
                    break
                case = hashlib.sha256((job["relative"]+"#"+job["fn"]).encode()).hexdigest()[:24]
                folder = contained(batch, case)
                folder.mkdir(mode=0o700, exist_ok=True)
                publish(folder / "job.json", json.dumps(job), root=root)
                row = rows[case] = {"target": job["relative"]+"#"+job["fn"]}
                record()
                try:
                    subprocess.run(["node_modules/.bin/tsx", "orchestration/live.ts", folder.relative_to(root).as_posix()],
                                   env=env, check=True, timeout=900)
                    state = json.loads(contained(folder, "progress.json").read_text())
                    row.update(repair_provider=(state.get("build") or {}).get("provider"), tirion_failure=state.get("tirionFailure"))
                    if state.get("stop"):
                        row["status"] = state["stop"]
                        continue
                    res = client.post("/runs", json=dict(case_id=case, base_sha=sha, seed=args.seed))
                    res.raise_for_status()
                    rid = res.json()["run_id"]
                    dest = contained(root, rid)
                    if res.json()["status"] == "queued":
                        # A.diff is the readiness marker, always written last.
                        for name in ("test_reproducer.py", "A.diff"):
                            publish(dest / name, contained(folder, name).read_text(), root=root)
                        worker.process_one(rid)
                    row.update(client.get("/runs/"+rid).json())
                    if contained(dest, "results.json").exists():
                        ev = json.loads((dest / "results.json").read_text())["candidates"]["A"]
                        row.update(sonar=ev["sonarqube"], gates=ev["gates"], evidence=str(dest / "results.json"))
                except Exception as exc:
                    row.update(status="parked", reason=type(exc).__name__, checkpoint=str(folder))
                finally:
                    if str(row.get("status","")).startswith(("Repair budget", "Unconfirmed probe", "Invalid model", "Tirion provider")):
                        row.update(reason=row["status"],status="parked")
                    logger.log_event(stage="target_finished",outcome=row.get("status","unknown"),
                                     case_id=batch_id,run_id=row.get("run_id"),details={"target":row["target"]})
                    record()
        finally:
            stop_updates.set()
            ticker.join()
            app.state.monitor.stop()
            elapsed = round(time.monotonic() - start, 2)
            logger.log_event(stage="batch_finished",outcome="finished",case_id=batch_id,duration_seconds=elapsed)
            events = []
            if settings.events_log_path.exists():
                for line in settings.events_log_path.read_text().splitlines():
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        continue
            runs = [r for r in rows.values() if "run_id" in r]
            begin = max((i for i,e in enumerate(events) if e.get("case_id")==batch_id and e.get("stage")=="batch_started"),default=0)
            report = generate_morning_report(runs=runs, events=events[begin:],
                                             pull_requests=[r for r in runs if r.get("pr_url")])
            report["elapsed_seconds"] = elapsed
            report["parked_jobs"] = sum(r.get("status")=="parked" for r in rows.values())
            report["evidence_references"] = [r["evidence"] for r in runs if r.get("evidence")]
            report.update(base_sha=sha, targets=list(rows.values()), actual_additional_cost_inr=None)
            publish(batch / "morning.json", json.dumps(report, indent=2), root=root)
            print(batch / "morning.json")
            lock.close()
    if any(row.get("status") == "parked" for row in rows.values()):
        raise SystemExit(2)


def dispatch(request):
    if not isinstance(request, dict) or set(request) != {"action", "key", "data"}:
        raise ValueError("Invalid stage request")
    action, key, data = request["action"], request["key"], request["data"]
    if not isinstance(key, str) or action not in ("load", "save", "test", "probe", "patch", "reference", "check"):
        raise ValueError("Invalid stage action or identifier")
    if action in ("load", "test") and data is not None:
        raise ValueError("Unexpected stage payload")
    if action == "save" and (not isinstance(data, dict) or type(data.get("next")) is not int
                             or not 0 <= data["next"] <= 5):
        raise ValueError("Invalid checkpoint")
    if action in ("patch", "check") and not isinstance(data, str):
        raise ValueError("Invalid source")
    return stage(action, key, data)


if __name__ == "__main__":
    if sys.argv[1:] == ["stage"]:
        print(dispatch(json.load(sys.stdin)))
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("repo", type=Path)
        parser.add_argument("--source", default="src")
        parser.add_argument("--seed", type=int, default=0)
        parser.add_argument("--hours", type=float, default=6)
        overnight(parser.parse_args())
