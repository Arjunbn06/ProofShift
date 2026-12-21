import json
from pathlib import Path

import pytest

from backend.night import discover, reproducer, stage
from backend.services.sonar import SonarConfig, SonarService
from backend.worker import _required_artifacts_present


def test_scan_patch_and_literal_reproducer(tmp_path):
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
    (tmp_path / "job.json").write_text(json.dumps(job))
    with pytest.raises(ValueError):
        stage("patch", tmp_path, original + "import os\n")
    with pytest.raises(ValueError):
        stage("patch", tmp_path, original)
    assert stage("patch", tmp_path, original.replace("a-b", "a+b")) == "ready"
    assert "+    return a+b" in (tmp_path / "A.diff").read_text()
    assert file.read_text() == original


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
