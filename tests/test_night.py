import hashlib
import json
from pathlib import Path

import pytest

from backend.night import discover, reproducer, stage
from backend.services.sonar import SonarConfig, SonarService
from backend.worker import _required_artifacts_present


def test_scan_patch_and_literal_reproducer(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    case = hashlib.sha256(b"src/sample.py#total").hexdigest()[:24]
    key = f"night/{'a'*40}/0/{case}"
    folder = tmp_path / key
    folder.mkdir(parents=True)
    tmp_path = folder.parent / "base"
    tmp_path.mkdir()
    src = tmp_path / "src"
    src.mkdir()
    file = src / "sample.py"
    original = 'def total(a,b):\n    """Add a and b."""\n    return a-b\n'
    file.write_text(original)
    (src / "broken.py").write_text("def ?")
    (src / "other.py").write_text("raise Exception('Never import during scanning')")
    job, = discover(tmp_path, "src", ["src/"])
    test = reproducer(job, {"args": ["'); raise Exception()", 3], "expected": 5})
    compile(test, "reproducer", "exec")
    assert "from sample import total" in test
    (folder / "job.json").write_text(json.dumps(job))
    with pytest.raises(ValueError):
        stage("patch", key, original + "import os\n")
    with pytest.raises(ValueError):
        stage("patch", key, original)
    assert stage("patch", key, original.replace("a-b", "a+b")) == "ready"
    assert "+    return a+b" in (folder / "A.diff").read_text()
    assert file.read_text() == original
    assert stage("save", key, {"next": 2}) == "saved"
    assert json.loads(stage("load", key, None))["state"] == {"next": 2}
    for field, value in [("file", "/etc/passwd"), ("root", "/"), ("relative", "../secret"),
                         ("fn", "other"), ("source", "..")]:
        (folder / "job.json").write_text(json.dumps({**job, field: value}))
        with pytest.raises(ValueError):
            stage("load", key, None)
    (folder / "job.json").write_text(json.dumps(job))
    file.unlink()
    file.symlink_to(folder / "job.json")
    with pytest.raises(ValueError):
        stage("load", key, None)


def test_only_complete_pair_is_ready(tmp_path):
    (tmp_path / "test_reproducer.py").write_text("example")
    (tmp_path / "B.diff").write_text("obsolete")
    assert not _required_artifacts_present(tmp_path)
    (tmp_path / "A.diff").write_text("ready")
    assert _required_artifacts_present(tmp_path)


def test_cloud_cannot_compare_same_project(tmp_path):
    config = SonarConfig(enabled=True, token="dummy", base_url="https://sonarcloud.io",
                         organization="org", base_key="same", candidate_key="same")
    result = SonarService(config).scan_and_compare(run_id="R01", candidate_id="A", source_dir=tmp_path)
    assert result.quality_gate_status == "UNVERIFIED"
    assert result.new_high_severity_issues is None


@pytest.mark.parametrize("key", ["/tmp", "../runs", "night/../../case", "night/"+"a"*40+"/0/"+"b"*24+"/.."])
def test_reject_case_escape(key):
    with pytest.raises(ValueError):
        stage("load", key, None)


def test_atomic_containment(tmp_path):
    from backend.atomic import publish
    root = tmp_path / "runs"
    root.mkdir()
    outside = tmp_path / "runs-other"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    for target in [outside / "x", root / "link/x", root / "../x"]:
        with pytest.raises(ValueError):
            publish(target, "bad", root=root)
    assert not list(outside.iterdir())
    target = root / "ok"
    publish(target, "one", root=root)
    publish(target, "two", root=root)
    assert target.read_text() == "two"
    assert target.stat().st_mode & 0o077 == 0


def test_overnight_checkpoint_and_report(tmp_path, monkeypatch):
    import subprocess
    from argparse import Namespace
    from backend.night import overnight

    repo = tmp_path / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    (src / "sample.py").write_text('def add(a,b):\n    """Add a and b."""\n    return a+b\n')
    for args in (["init", "-q"], ["add", "src"], ["-c", "user.name=Test", "-c",
                 "user.email=test@example.invalid", "commit", "--no-gpg-sign", "-qm", "test"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    root = tmp_path / "runs"
    monkeypatch.setenv("RUNS_DIR", str(root))
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(tmp_path / "test.db"))
    monkeypatch.setenv("EVENTS_LOG_PATH", str(tmp_path / "events.jsonl"))
    real_run = subprocess.run
    def checkpoint(command, **kwargs):
        if command[0] != "node_modules/.bin/tsx":
            return real_run(command, **kwargs)
        assert kwargs["env"]["RUNS_DIR"] == str(root)
        assert "SONAR_TOKEN" not in kwargs["env"]
        stage("save", command[-1], {"next": 5, "stop": "No documented suspicion"})
    monkeypatch.setattr(subprocess, "run", checkpoint)
    args = Namespace(repo=repo, source="src", hours=0.01, seed=1)
    overnight(args)
    overnight(args)
    report, = root.rglob("morning.json")
    result = json.loads(report.read_text())
    assert result["targets"][0]["status"] == "No documented suspicion"
    assert result["evidence_references"] == []
    assert result["actual_additional_cost_inr"] is None


@pytest.mark.docker_integration
def test_overnight_real_patch_cannot_bypass_sonar(tmp_path, monkeypatch):
    """Feed a controlled proposal through the actual API, worker, and Docker."""
    import subprocess
    from argparse import Namespace
    from backend.night import overnight

    repo = tmp_path / "repo"
    src = repo / "src"
    src.mkdir(parents=True)
    original = 'def total(a,b):\n    """Add."""\n    return a-b\n'
    (src / "calc.py").write_text(original)
    (repo / "tests").mkdir()
    (repo / "tests/test_calc.py").write_text("from calc import total\ndef test_zero(): assert total(5,0)==5\n")
    for args in (["init","-q"],["add","src","tests"],["-c","user.name=Test","-c",
                 "user.email=local@example.invalid","commit","--no-gpg-sign","-qm","fixture"]):
        subprocess.run(["git",*args],cwd=repo,check=True)
    root=tmp_path/"runs"
    monkeypatch.setenv("RUNS_DIR",str(root))
    monkeypatch.setenv("DATABASE_URL","sqlite:///"+str(tmp_path/"audit.db"))
    monkeypatch.setenv("EVENTS_LOG_PATH",str(tmp_path/"events.jsonl"))
    monkeypatch.setenv("SONAR_ENABLED","false")
    monkeypatch.setenv("GITHUB_PUBLISH_ENABLED","false")
    monkeypatch.setenv("PROOFSHIFT_LOCAL_ONLY","1")
    real_run=subprocess.run
    def controlled(command, **kw):
        if command[0]!="node_modules/.bin/tsx":
            return real_run(command,**kw)
        assert kw["env"]["PROOFSHIFT_LOCAL_ONLY"]=="1"
        key=command[-1]
        assert stage("probe",key,{"args":[2,3],"expected":5})=="confirmed"
        assert stage("patch",key,original.replace("a-b","a+b"))=="ready"
        stage("save",key,{"next":5,"build":{"provider":"fixture"}})
    monkeypatch.setattr(subprocess,"run",controlled)
    args=Namespace(repo=repo,source="src",hours=0.1,seed=11)
    overnight(args)
    report,=root.rglob("morning.json")
    row=json.loads(report.read_text())["targets"][0]
    assert row["status"]=="rejected",row
    assert row["gates"]["patched_reproducer_passed"]
    assert row["gates"]["zero_regressions"]
    assert not row["gates"]["sonar_quality_gate_passed"]
    assert row["sonar"]["quality_gate_status"]=="UNVERIFIED"
    assert (src/"calc.py").read_text()==original
