from types import SimpleNamespace

import pytest

from scripts import mutation_queue as queue


def test_distinct_replayable_mutations(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(queue,"SUITES",{"runner":"test_runner.py"})
    file=tmp_path/"backend/services/runner.py"
    file.parent.mkdir(parents=True)
    source="def check(x):\n    return not (x + 1 > 0 and True)\n"
    file.write_text(source)
    tasks=list(queue.plan())
    assert len({t["id"] for t in tasks})==len(tasks)>10
    assert tasks==list(queue.plan())
    monkeypatch.setattr(queue.subprocess,"check_output",lambda *a,**kw:"backend/services/runner.py\0")
    monkeypatch.setattr(queue, "_docker_executable", lambda: "/usr/bin/docker")
    def run(config):
        assert config.docker_binary == "/usr/bin/docker"
        assert config.workspace_dir!=tmp_path
        assert (config.workspace_dir/"backend/services/runner.py").read_text()!=source
        return SimpleNamespace(status="failed",failure_kind="assertion",passed=2,failed=1,collected=3,duration_seconds=1)
    monkeypatch.setattr(queue,"run_pytest_in_sandbox",run)
    assert queue.execute(tasks[0])["failed"]==1
    assert file.read_text()==source
    with pytest.raises(ValueError,match="Target changed"):
        queue.execute(dict(tasks[0],before="stale"))
    with pytest.raises(ValueError,match="Unknown"):
        queue.execute({"module":"../other"})
