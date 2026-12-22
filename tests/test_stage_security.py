import hashlib
import json
from types import SimpleNamespace

import pytest

from backend import night
from backend.atomic import contained, publish
from scripts import properties


def test_property_matrix_replay_and_detection(monkeypatch):
    expected = dict(accepted=1296, rejected=1296, mismatches=0, failures=[])
    assert properties.check_batch(42, 432) == expected
    monkeypatch.setattr(properties, "contained", lambda *args: None)
    broken = properties.check_batch(42, 10)
    assert broken == properties.check_batch(42, 10)
    assert broken["mismatches"] == 10
    assert len(broken["failures"]) == 3
    assert all(not f["expected"] for f in broken["failures"])
    for seed in [-1, True, 2**48]:
        with pytest.raises(ValueError):
            properties.check_batch(seed, 1)


@pytest.mark.parametrize("request_data", [
    [], {}, {"action":"probe","key":"x"}, {"action":"-c","key":"x","data":None},
    {"action":"load","key":1,"data":None}, {"action":"load","key":"x","data":"bad"},
    {"action":"save","key":"x","data":None}, {"action":"save","key":"x","data":{"next":True}},
    {"action":"save","key":"x","data":{"next":6}}, {"action":"patch","key":"x","data":{}},
    {"action":"load","key":"../../job","data":None},
])
def test_invalid_protocol(request_data):
    with pytest.raises(ValueError):
        night.dispatch(request_data)


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path))
    digest = hashlib.sha256(b"src/sample.py#total").hexdigest()[:24]
    key = f"night/{'b'*64}/-1/{digest}"
    folder = tmp_path / key
    folder.mkdir(parents=True)
    base = folder.parent / "base"
    src = base / "src"
    src.mkdir(parents=True)
    (src / "sample.py").write_text('def total(a,b=0):\n    """Add."""\n    return a-b\n')
    for name in ["__init__", "class", "x-y", "large"]:
        (src / (name+".py")).write_text(" " * 13000 if name == "large" else "")
    (src / "alias.py").symlink_to(src / "sample.py")
    assert not list(night.discover(base,"src",["lib/"]))
    job, = night.discover(base,"src",["src/"])
    (folder / "job.json").write_text(json.dumps(job))
    return key, folder


def test_checkpoint_and_invalid_examples(case):
    key, folder = case
    def call(action, data=None):
        return night.dispatch(dict(action=action, key=key, data=data))
    assert json.loads(call("load"))["state"] == {"next":0}
    assert call("save", {"next":2}) == "saved"
    assert json.loads(call("load"))["state"]["next"] == 2
    for args in [[], [1,2,3]]:
        assert call("probe", {"args":args,"expected":2}) == "Unsupported positional example"
    assert not (folder/"test_reproducer.py").exists()
    for data in [None, {"args":"x","expected":1},{"args":[],"expected":"x"*5000}]:
        assert call("probe", data) == "Invalid model example"
    assert call("probe", {"unsupported": True}) == "No deterministic example"
    for source in ["def other(): pass", "def total(): pass\ndef total(): pass"]:
        with pytest.raises(ValueError):
            call("patch",source)


@pytest.mark.parametrize("signature", ["x: Path","x: pathlib.Path","x: Engine","x: Session","x, *, y"])
def test_incompatible_callable(signature):
    assert not night.accepts_example({"fn":"target"},f"def target({signature}): pass",{"args":[1]})


@pytest.mark.parametrize("status,kind,failed,collected,verdict",[
    ("passed","none",0,1,"matched"),("failed","assertion",1,1,"confirmed"),
    ("error","collection",0,0,"Unconfirmed probe: error/collection"),
    ("failed","assertion",2,2,"Unconfirmed probe: failed/assertion"),
    ("failed","assertion",1,2,"Unconfirmed probe: failed/assertion"),
])
def test_probe_requires_single_assertion(case,monkeypatch,status,kind,failed,collected,verdict):
    key, folder = case
    def sandbox(config):
        assert config.workspace_dir == folder.parent / "base"
        assert config.test_mount_path == folder / "test_reproducer.py"
        return SimpleNamespace(status=status,failure_kind=kind,failed=failed,collected=collected,
                               to_contract_outcome=lambda:{"status":status})
    monkeypatch.setattr(night,"run_pytest_in_sandbox",sandbox)
    assert night.stage("probe",key,{"args":[2,3],"expected":5}) == verdict
    assert "from sample import total" in json.loads(night.stage("test",key,None))
    assert json.loads((folder/"probe.json").read_text())["status"] == status


def test_replacement_failure_preserves_prior_checkpoint(tmp_path,monkeypatch):
    link=tmp_path/"link"
    link.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        contained(link,"child")
    file=tmp_path/"report"
    file.write_text("prior")
    def fail(*args,**kw):
        raise OSError("cannot replace")
    monkeypatch.setattr("backend.atomic.os.replace",fail)
    with pytest.raises(OSError):
        publish(file,"next",root=tmp_path)
    assert file.read_text()=="prior"
    assert not list(tmp_path.glob(".publish-*"))


def test_discovery_ignores_unusable_functions_and_missing_targets(case):
    key,folder=case
    root=folder.parent/"base"
    file=root/"src/sample.py"
    file.write_text('def _private():\n    """Internal."""\n    pass\ndef undocumented(): pass\n')
    assert list(night.discover(root,"src",["src/"]))==[]
    with pytest.raises(ValueError,match="Unknown target"):
        night.stage("load",key,None)


def test_stage_entrypoint_requires_exact_protocol(case,monkeypatch,capsys):
    import runpy
    import io
    key,_=case
    monkeypatch.setattr("sys.argv",["backend.night","stage"])
    monkeypatch.setattr("sys.stdin",io.StringIO(json.dumps({"action":"load","key":key,"data":None})))
    runpy.run_path(night.__file__,run_name="__main__")
    assert json.loads(capsys.readouterr().out)["job"]["fn"]=="total"
    monkeypatch.setattr("sys.argv",["backend.night","--help"])
    with pytest.raises(SystemExit) as err:
        runpy.run_path(night.__file__,run_name="__main__")
    assert err.value.code==0


def test_reproducer_oracle_requires_matching_types_and_recomputes_discount():
    from backend.evidence import pricing_example,valid_example
    job={"module":"pricing.calculator","fn":"calculate_line_total"}
    source="def calculate_line_total(price:float, qty:int, off:float, tax:float)->float: pass"
    bad={"args":[100,5,10,0.05],"expected":{"line_total":575}}
    assert not valid_example(job,source,bad)
    case=pricing_example(job,bad["args"])
    assert valid_example(job,source,case)
    assert case["expected"]==pytest.approx(472.5)
    assert pricing_example(job,[19.99,3,10,0.07])["expected"]==pytest.approx(57.75)
    for args in [[],[1,True],[1,-2],[10,1,120],[10,1,10,2],[None,1]]:
        assert pricing_example(job,args) is None
    assert pricing_example({"module":"other","fn":"calculate_line_total"},bad["args"]) is None

def test_corrective_preflight_uses_disposable_copy(case,monkeypatch):
    key,folder=case
    src=folder.parent/"base/src"
    (src/"alias.py").unlink()
    original=(src/"sample.py").read_text()
    (folder/"test_reproducer.py").write_text("def test_add(): assert True")
    fixed=original.replace("a-b","a+b")
    def sandbox(config):
        assert (config.workspace_dir/"src/sample.py").read_text()==fixed
        assert config.test_mount_path==folder/"test_reproducer.py"
        return SimpleNamespace(status="passed",passed=1,collected=1)
    monkeypatch.setattr(night,"run_pytest_in_sandbox",sandbox)
    assert night.stage("check",key,fixed)=="passed"
    assert night.stage("check",key,original).startswith("Invalid syntax")
    assert night.stage("check",key,"").startswith("Missing")
    assert (src/"sample.py").read_text()==original


def test_bulk_rounding_defaults_and_annotations():
    from backend.evidence import pricing_example,matches
    import ast
    bulk={"module":"pricing.calculator","fn":"calculate_bulk_total"}
    assert pricing_example(bulk,[1.005,10])["expected"]==pytest.approx(9.05)
    assert pricing_example(bulk,[2,9])["expected"]==pytest.approx(18)
    assert pricing_example(bulk,[2,4,0]) is None
    assert pricing_example(dict(bulk,fn="apply_percentage_discount"),[50,25])["expected"]==pytest.approx(37.5)
    assert matches(ast.parse("str | None",mode="eval").body,None)
    assert not matches(ast.parse("int",mode="eval").body,False)
