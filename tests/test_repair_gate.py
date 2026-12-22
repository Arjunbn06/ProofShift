import json
from io import StringIO
from unittest.mock import Mock

import pytest

from backend import repair_gate
from backend.services.sonar import SonarScanResult


@pytest.mark.parametrize("gate,high,analysis,expected", [
    ("OK", 0, "id", True), ("ERROR", 0, "id", False), ("OK", None, "id", False),
    ("OK", 1, "id", False), ("OK", 0, None, False),
])
def test_compare_uses_distinct_snapshots_and_verified_results(gate,high,analysis,expected):
    roots=[]
    def scan(**kw):
        root=kw["source_dir"]
        roots.append(root)
        text=(root/"src/arithmetic.py").read_text()
        if kw["candidate_id"] is None:
            assert text=="old"
            return SonarScanResult("ERROR",scan_id="before",analysis_id="old-id",project_key="base")
        assert text=="new" and kw["baseline_scan_id"]=="before" and kw["baseline_project_key"]=="base"
        return SonarScanResult(gate,analysis_id=analysis,new_high_severity_issues=high)
    result=repair_gate.compare("old","new",Mock(scan_and_compare=scan))
    assert result["verified"] is expected
    assert roots[0]!=roots[1] and not any(path.exists() for path in roots)


def test_missing_credentials_fail_closed(monkeypatch,capsys):
    monkeypatch.setenv("SONAR_TOKEN","")
    monkeypatch.setenv("SONAR_BASE_KEY","base")
    monkeypatch.setattr("sys.stdin",StringIO('{"original":"a","repaired":"b"}'))
    repair_gate.main()
    result=json.loads(capsys.readouterr().out)
    assert not result["verified"] and result["baseline"]["quality_gate_status"]=="UNVERIFIED"
    monkeypatch.setenv("SONAR_BASE_KEY","Arjunbn06_ProofShift")
    with pytest.raises(ValueError):
        repair_gate.main()


@pytest.mark.parametrize("source",["","old",None,"x"*16001])
def test_rejects_bad_modules_before_scan(source):
    with pytest.raises(ValueError):
        repair_gate.compare("old",source,None)
