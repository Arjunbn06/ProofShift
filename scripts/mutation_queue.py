"""First-order mutation analysis. Only isolated copies are modified, never the checkout."""
import ast
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from backend.services.sandbox import SandboxRunConfig, run_pytest_in_sandbox

SUITES = {
    "runner": "test_runner.py",
    "evaluator": "test_monitor_reporter_evaluator.py",
    "reporter": "test_monitor_reporter_evaluator.py",
    "monitor": "test_monitor_reporter_evaluator.py",
    "sandbox": "test_sandbox.py",
    "github": "test_github.py",
    "sonar": "test_sonar.py",
}
COMPARISONS = ("==", "!=", "<", ">", "<=", ">=")


def alternatives(node):
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        op = node.ops[0]
        options = COMPARISONS if isinstance(op, (ast.Eq,ast.NotEq,ast.Lt,ast.Gt,ast.LtE,ast.GtE)) else ()
        for symbol in options:
            yield f"({ast.unparse(node.left)}) {symbol} ({ast.unparse(node.comparators[0])})"
    if isinstance(node, ast.BoolOp):
        yield ast.unparse(ast.BoolOp(ast.Or() if isinstance(node.op,ast.And) else ast.And(),node.values))
    if isinstance(node, ast.Constant):
        if type(node.value) is bool:
            yield str(not node.value)
        elif type(node.value) in (int,float):
            for value in sorted({0,1,node.value-1,node.value+1}):
                yield repr(value)
    if isinstance(node, ast.BinOp) and isinstance(node.op,(ast.Add,ast.Sub,ast.Mult,ast.Div,ast.FloorDiv)):
        for symbol in ("+", "-", "*", "/", "//"):
            yield f"({ast.unparse(node.left)}) {symbol} ({ast.unparse(node.right)})"
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield ast.unparse(node.operand)


def tasks(module, text):
    tree = ast.parse(text)
    seen = set()
    lines = text.encode().splitlines(keepends=True)
    for node in ast.walk(tree):
        if not hasattr(node, "lineno") or node.lineno != node.end_lineno:
            continue
        line = lines[node.lineno-1]
        for replacement in alternatives(node):
            changed = line[:node.col_offset] + b"(" + replacement.encode() + b")" + line[node.end_col_offset:]
            try:
                replacement_node = ast.parse(replacement, mode="eval").body
                if ast.dump(node) == ast.dump(replacement_node):
                    continue
                compile(b"".join(lines[:node.lineno-1]+[changed]+lines[node.lineno:]), module, "exec")
            except (SyntaxError, ValueError):
                continue
            identity = f"{node.lineno}:{node.col_offset}:{node.end_col_offset}:{ast.dump(replacement_node)}"
            if identity in seen:
                continue
            seen.add(identity)
            yield dict(module=module, line=node.lineno, before=line.decode().strip(),
                       after=changed.decode().rstrip("\r\n"), suite=SUITES[module],
                       id=hashlib.sha256((module+identity).encode()).hexdigest()[:24])


def plan():
    for module in SUITES:
        yield from tasks(module, Path(f"backend/services/{module}.py").read_text())


def _docker_executable():
    for path in (Path("/usr/bin/docker"), Path("/usr/local/bin/docker")):
        if path.is_file():
            return str(path)
    raise FileNotFoundError("Install Docker at /usr/bin/docker or /usr/local/bin/docker")


def execute(task):
    module = task["module"]
    if module not in SUITES:
        raise ValueError("Unknown module")
    with tempfile.TemporaryDirectory() as folder:
        workspace = Path(folder)/"workspace"
        for path in subprocess.check_output(["/usr/bin/git","ls-files","-z","contracts","backend","tests","benchmark/development","scripts"],text=True).split("\0"):
            if not path or not path.endswith((".py",".toml",".diff",".json")):
                continue
            if Path(path).is_symlink() or not Path(path).resolve().is_relative_to(Path.cwd()):
                raise ValueError("Unsafe tracked file")
            dest = workspace / path
            dest.parent.mkdir(parents=True,exist_ok=True)
            dest.write_bytes(Path(path).read_bytes())
        file=workspace/f"backend/services/{module}.py"
        if "line" in task:
            lines=file.read_text().splitlines()
            if lines[task["line"]-1].strip()!=task["before"]:
                raise ValueError("Target changed since planning")
            lines[task["line"]-1]=task["after"]
            file.write_text("\n".join(lines)+"\n")
        result=run_pytest_in_sandbox(SandboxRunConfig(workspace_dir=workspace,
            output_dir=Path(folder)/"evidence",target_path="tests/"+SUITES[module],
            pythonpath_subdir=".", label="mutation", docker_binary=_docker_executable()))
        return dict(status=result.status,kind=result.failure_kind,passed=result.passed,
                    failed=result.failed,collected=result.collected,seconds=result.duration_seconds)


if __name__=="__main__":
    if sys.argv[1:]==["plan"]:
        print(json.dumps(list(plan())))
    elif sys.argv[1:]==["execute"]:
        print(json.dumps(execute(json.load(sys.stdin))))
